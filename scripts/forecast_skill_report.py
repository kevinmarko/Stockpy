"""
scripts/forecast_skill_report.py
================================
Forecasting rebuild F1: per-model skill against the naive ("price stays
flat") baseline, scored on log error, straight from the ``forecast_errors``
ledger. Read-only: it opens ``ForecastTracker(readonly=True)`` and never
writes.

For each horizon it prints, per model:

* ``n`` -- scored (model, naive) pairs, one per symbol x US/Eastern day
* median ``|ln(forecast / actual)|`` for the model and for naive on the
  SAME pairs
* % of pairs where the model beat naive
* direction hit rate (sign of forecast vs price-at-forecast-time, compared
  to the sign of the realized move)
* a two-sided sign-test p-value on wins vs losses

Symbols priced below ``--min-price`` (default $1) at forecast time are
excluded. The math is ``forecasting.forecast_tracker.compute_skill_vs_naive``.

That first table pairs each model with naive on ITS OWN matured days, so two
models' rows are not comparable with each other (a model that only ran on
calm days looks better than one that ran through a selloff). Each horizon
therefore also prints a **matched** table (2026-11): every model scored, by
the same ``compute_skill_vs_naive``, only on the (symbol, day) pairs where
ALL compared models and naive matured
(``ForecastTracker.matched_skill_vs_naive``). Rank models on the matched
table. ``--models arima,blend,...`` picks the compared set; by default it is
every model with matured rows, minus any with under half the best-covered
model's days (listed as excluded, with the reason). Rows whose price at
forecast origin was below $1 are unscorable and never counted
(``MIN_SCORABLE_ORIGIN_PRICE``).

**Honest N** (2026-11-25, ``forecasting/forecast_skill_honest_n.py``): each
horizon also prints an HONEST-N table for the matched models. Daily pairs of
an h-day forecast overlap and symbols on one day share the market move, so
the raw ``n`` and sign test overstate the evidence. Per model it shows raw
``n`` beside distinct origin dates and independent windows (~dates / h);
the win share (wins / (wins + losses), ties shown separately) and sign test
on pairs THINNED to origins >= h business days apart per symbol; an
overlap-robust HAR t-test (a DM-type test, EWC fixed-b: the Diebold-Mariano
idea with a fixed-b equal-weighted-cosine variance and a t reference) over the per-date mean log-error difference
model - naive (EWC long-run variance, t with B = dates // 2h dof; n/a below
max(10, 4h) dates) and a sign test on non-overlapping dates (the
conservative headline); the error ratio (model median / naive median
|log err|, < 1 beats naive; n/a below 10 dates, sorted last); and the
direction hit rate beside the "always up" / "always down" hit rates on the
same pairs (never 50%; edge n/a below 10 non-overlapping dates). It also
prints how often ``gated_blend`` fell back to naive. Values below a minimum
are NaN (``n/a``, ``null`` in JSON) with a reason.
Duplicate ledger rows are collapsed to the last one per (symbol, model,
horizon, ET day) before any of this, as every skill reader already does.
``--non-overlapping`` also prints the standard model table on the thinned
matched pairs; ``--no-honest`` drops the honest block.

``--gate`` (forecasting rebuild F3) prints the shadow-period side-by-side
instead: ``blend`` (the live blend) vs ``gated_blend`` (the naive-gated blend
recorded in shadow) vs ``naive``, scored on the same matured days, plus how
often the gate fell back to naive and which models it admitted. This is the
review to run before turning ``FORECAST_NAIVE_GATE_ENABLED`` on.

``--aci`` (2026-12, report-only) prints, per horizon, the realized coverage
of the Monte Carlo 90% band three ways on the same matured rows: the raw
model band, the band as published (the split-conformal ``band_scale`` it was
recorded with) and the band Adaptive Conformal Inference (Gibbs & Candes
2021) would have produced with delayed feedback, pooled across symbols
(``forecasting/forecast_band_aci.py``). It changes no forecast, band or
ledger row. ``--aci-gamma`` / ``--aci-alpha`` set the step size and target
miscoverage (defaults 0.005 / 0.10).

Usage::

    python scripts/forecast_skill_report.py                      # all horizons
    python scripts/forecast_skill_report.py --horizon 10 --window-days 365
    python scripts/forecast_skill_report.py --json
    python scripts/forecast_skill_report.py --models arima,monte_carlo,monte_carlo_median,monte_carlo_t,blend
    python scripts/forecast_skill_report.py --gate               # F3 side-by-side
    python scripts/forecast_skill_report.py --horizon 10 --non-overlapping
    python scripts/forecast_skill_report.py --aci --window-days 365   # band coverage: raw / published / ACI
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

DEFAULT_HORIZONS = (10, 30, 60, 90)


def build_report(
    horizons: Sequence[int],
    window_days: Optional[int] = None,
    min_price: float = 1.0,
    db_path: Optional[str] = None,
    models: Optional[Sequence[str]] = None,
    honest: bool = True,
) -> Dict[str, Any]:
    """Return ``{"window_days", "min_price", "db_path", "horizons": [...]}``,
    one ``ForecastTracker.skill_vs_naive`` result per horizon, each carrying
    a ``"matched"`` key: ``ForecastTracker.matched_skill_vs_naive`` for the
    same horizon/window (``models`` = the compared set, default automatic),
    and, when ``honest``, an ``"honest"`` key
    (``forecast_skill_honest_n.honest_n_report`` on the same rows) plus
    ``"dedup"`` (ledger rows read vs rows left after the per-day collapse).

    ``window_days`` defaults to ``settings.FORECAST_SKILL_WINDOW_DAYS`` -- the
    same window the live skill-weighted blend uses.

    The builder lives in ``forecasting.forecast_skill_report.build_report``
    (moved 2026-11-26, behavior unchanged); this wrapper keeps the CLI's API.
    """
    from forecasting.forecast_skill_report import build_report as _build_report

    return _build_report(horizons, window_days=window_days, min_price=min_price,
                         db_path=db_path, models=models, honest=honest)


def build_gate_report(
    horizons: Sequence[int],
    window_days: Optional[int] = None,
    min_price: float = 1.0,
    db_path: Optional[str] = None,
    as_of: Optional[datetime] = None,
) -> Dict[str, Any]:
    """F3 side-by-side: one ``ForecastTracker.gate_side_by_side`` result per
    horizon, plus the gate settings in force and, per horizon, whether the
    gate can admit any model yet (``res["lock"]``, :func:`gate_lock_status`,
    judged at ``as_of``, default now). Read-only."""
    from forecasting.forecast_tracker import ForecastTracker
    from settings import settings

    window = int(window_days) if window_days is not None else int(settings.FORECAST_SKILL_WINDOW_DAYS)
    tracker = ForecastTracker(db_path=db_path, readonly=True)
    min_obs = int(getattr(settings, "FORECAST_NAIVE_GATE_MIN_OBS", 60))
    now = as_of if as_of is not None else datetime.now(timezone.utc)
    horizon_results = []
    for h in horizons:
        res = tracker.gate_side_by_side(int(h), window, min_price=min_price)
        res["lock"] = gate_lock_status(tracker, int(h), window, min_obs, now, min_price=min_price)
        horizon_results.append(res)
    return {
        "window_days": window,
        "min_price": float(min_price),
        "db_path": tracker._db_path,  # noqa: SLF001 -- report which ledger was read
        "gate_enabled": bool(getattr(settings, "FORECAST_NAIVE_GATE_ENABLED", False)),
        "gate_min_improvement": float(getattr(settings, "FORECAST_NAIVE_GATE_MIN_IMPROVEMENT", 0.005)),
        "gate_min_obs": min_obs,
        "horizons": horizon_results,
    }


def gate_lock_status(
    tracker: Any,
    horizon_days: int,
    window_days: int,
    min_obs: int,
    as_of: datetime,
    min_price: float = 1.0,
) -> Dict[str, Any]:
    """Can the naive gate admit ANY model at this horizon yet?

    The gate admits a model only with ``n_eff >= min_obs`` NON-overlapping
    scored outcomes for that symbol and horizon (2026-11-19 review, finding
    12). One new non-overlapping outcome can complete at most every
    ``horizon_days`` trading days, so a young ledger can hold the gate shut
    for years whatever the models' skill: at ``min_obs = 60`` an h=10 symbol
    needs ~600 trading days of matured forecasts. This reads the exact stats
    the live gate reads (``ForecastTracker.naive_gate_stats_many`` at
    ``as_of``) for every symbol forecast at this horizon in the window and
    reports how many could be admitted, the best ``n_eff`` so far, and the
    earliest date the best one could reach ``min_obs`` (``as_of`` plus
    ``horizon_days`` business days per missing outcome: a lower bound that
    assumes a forecast every trading day).

    Blend-ineligible and retired models are skipped, as the gate skips them.
    A symbol whose stats read failed is counted in ``error_symbols`` and
    never treated as zero history. Never raises: a failure returns
    ``{"reason": "error: ..."}`` and the renderer says the lock is unknown.
    """
    try:
        import pandas as pd

        from forecasting.forecast_tracker import (
            NON_BLEND_MODEL_NAMES, RETIRED_MODEL_NAMES, compute_naive_gate,
        )
        from settings import settings as _st

        margin = float(_st.FORECAST_NAIVE_GATE_MIN_IMPROVEMENT)
        max_p = float(_st.FORECAST_NAIVE_GATE_MAX_P_VALUE)

        h = int(horizon_days)
        symbols = sorted(set(tracker.get_covered_symbols(horizon_days=h, window_days=int(window_days))))
        out: Dict[str, Any] = {
            "reason": None, "min_obs": int(min_obs), "symbols": len(symbols),
            "symbols_ready": 0, "error_symbols": 0, "best_n_eff": 0,
            "best_symbol": None, "best_model": None, "earliest_admission": None,
            # Symbols publishing a model forecast: on the margin alone (the rule
            # before 2026-12) and under the rule in force.
            "symbols_qualifying_margin_only": 0, "symbols_qualifying": 0, "max_p_value": max_p,
        }
        if not symbols:
            out["reason"] = "no symbols forecast at this horizon in the window"
            return out
        stats = tracker.naive_gate_stats_many(
            symbols, [h], int(window_days), as_of, min_price=min_price, min_obs=int(min_obs),
        )
        best = (-1, "", "")
        for sym in symbols:
            res = stats.get(sym) or {}
            if res.get("reason") == "error":
                out["error_symbols"] += 1
                continue
            ready = False
            for model, s in sorted(((res.get("by_horizon") or {}).get(h) or {}).items()):
                if model in NON_BLEND_MODEL_NAMES or model in RETIRED_MODEL_NAMES:
                    continue
                n_eff = (s or {}).get("n_eff")
                if n_eff is None:
                    continue
                n_eff = int(n_eff)
                if n_eff >= int(min_obs):
                    ready = True
                if (n_eff, sym, model) > best:
                    best = (n_eff, sym, model)
            out["symbols_ready"] += int(ready)
            if ready:
                st = (res.get("by_horizon") or {}).get(h) or {}
                for key, p in (("symbols_qualifying_margin_only", 1.0), ("symbols_qualifying", max_p)):
                    dec = compute_naive_gate(st, list(st), margin, int(min_obs), max_p_value=p)
                    out[key] += int(not dec["fallback_to_naive"])
        if best[0] >= 0:
            out["best_n_eff"], out["best_symbol"], out["best_model"] = best
        if out["error_symbols"] == len(symbols):
            # No symbol's history was read: the lock is unknown, not LOCKED, and
            # there is no ETA to compute (batch review 31; CONSTRAINT #4).
            out["reason"] = f"stats unreadable for all {len(symbols)} symbols"
            return out
        missing = int(min_obs) - int(out["best_n_eff"])
        # An ETA only when every symbol was read: an unreadable one could be the
        # one already past min_obs.
        if out["symbols_ready"] == 0 and missing > 0 and out["error_symbols"] == 0:
            start = pd.Timestamp(as_of)
            start = (start.tz_localize("UTC") if start.tzinfo is None else start)
            start = start.tz_convert("America/New_York").tz_localize(None).normalize()
            out["earliest_admission"] = (start + pd.offsets.BDay(missing * h)).strftime("%Y-%m-%d")
        return out
    except Exception as exc:  # CONSTRAINT #6: a report line, never a crash
        return {"reason": f"error: {exc}"}


def _gate_lock_line(lock: Optional[Dict[str, Any]], horizon_days: int) -> Optional[str]:
    """One line: is the gate structurally able to admit a model here?"""
    if not lock:
        return None
    reason = lock.get("reason")
    if reason:
        return f"  gate lock: unknown ({reason})"
    min_obs, n_sym, ready = lock["min_obs"], lock["symbols"], lock["symbols_ready"]
    err = lock.get("error_symbols") or 0
    err_txt = f"; stats unreadable for {err} symbols" if err else ""
    best = (f"best n_eff {lock['best_n_eff']} ({lock['best_symbol']} {lock['best_model']})"
            if lock.get("best_symbol") else "no scored outcomes yet")
    if ready:
        qual = ""
        if "symbols_qualifying" in lock:
            qual = (f"; {lock['symbols_qualifying']} publish a model forecast now "
                    f"({lock['symbols_qualifying_margin_only']} on the margin alone, without the test)")
        return (f"  gate lock: OPEN for {ready} of {n_sym} symbols (n_eff >= min_obs {min_obs}); "
                f"{best}{err_txt}{qual}")
    eta = lock.get("earliest_admission")
    eta_txt = (f"; earliest possible admission ~{eta} (one new non-overlapping outcome per "
               f"{horizon_days} trading days)") if eta else ""
    if err:
        # Some symbols unreadable and none of the readable ones ready: locked
        # only among what was read (an unreadable symbol could be ready).
        return (f"  gate lock: LOCKED among the {n_sym - err} readable symbols (none has min_obs "
                f"{min_obs} non-overlapping outcomes); unknown for {err} unreadable; {best}")
    return (f"  gate lock: LOCKED, 0 of {n_sym} symbols have min_obs {min_obs} non-overlapping "
            f"outcomes, so it publishes naive whatever the models' skill; {best}{eta_txt}{err_txt}")


def render_gate_text(report: Dict[str, Any]) -> str:
    lines: List[str] = [
        f"Naive gate side-by-side (log error)  window={report['window_days']}d  "
        f"min_price=${report['min_price']:.2f}",
        f"gate: {'ON (publishing gated_blend)' if report['gate_enabled'] else 'OFF (shadow only)'}  "
        f"min_improvement={report['gate_min_improvement']:.2%}  min_obs={report['gate_min_obs']}",
        f"ledger: {report['db_path']}",
    ]
    for res in report["horizons"]:
        h = res["horizon_days"]
        lines.append("")
        lines.append(f"== horizon {h} trading days: blend vs gated_blend vs naive ==")
        act = res.get("activity") or {}
        models = res.get("models") or {}
        n_common = res.get("n_common_days", 0)
        if not models:
            reason = res.get("reason") or "n=0, not yet scorable"
            due = act.get("first_pending_due")
            suffix = f"; first gated_blend rows mature ~{due}" if due else ""
            lines.append(f"  n=0, not yet scorable ({reason}{suffix})")
        else:
            lines.append(f"  scored on {n_common} (symbol, day) pairs where all three matured")
            lines.append(
                f"  {'model':<14}{'n':>7}{'med|lnE|':>10}{'%beat':>8}{'dir hit':>9}{'sign p':>10}"
            )
            naive_med = None
            for name in ("blend", "gated_blend"):
                s = models.get(name)
                if not s:
                    lines.append(f"  {name:<14}{0:>7}  (no scored pairs)")
                    continue
                naive_med = s["naive_median_abs_log_error"]
                pct = s["pct_beating_naive"] * 100.0
                dir_hit = s["direction_hit_rate"] * 100.0 if s["direction_hit_rate"] is not None else None
                lines.append(
                    f"  {name:<14}{s['n']:>7}{s['median_abs_log_error']:>10.4f}{pct:>7.1f}%"
                    f"{_fmt(dir_hit, '>8.1f')}{'%' if dir_hit is not None else ' '}"
                    f"{_fmt(s['sign_test_p'], '>10.2g')}"
                )
            if naive_med is not None:
                lines.append(f"  {'naive':<14}{n_common:>7}{naive_med:>10.4f}{'(baseline)':>18}")
            h2h = res.get("head_to_head")
            if h2h:
                lines.append(
                    f"  gated_blend vs blend: better on {h2h['pct_beating_naive'] * 100.0:.1f}% of "
                    f"{h2h['n']} days (wins {h2h['wins']}, losses {h2h['losses']}, ties {h2h['ties']}), "
                    f"sign p={_fmt(h2h['sign_test_p'], '.2g')}"
                )
        days = act.get("days", 0)
        if days:
            fb = act.get("fallback_days", 0)
            adm = act.get("admitted_counts") or {}
            adm_txt = ", ".join(f"{m} {c}" for m, c in adm.items()) or "none"
            # Activity counts every day the gate decided, sub-$1 and unscorable
            # days included, so it can exceed the scored pairs above; say how
            # many of them the comparison cannot score (batch review 31, br008).
            unsc = int(act.get("unscorable_days") or 0)
            unsc_txt = f", {unsc} unscorable" if unsc else ""
            lines.append(
                f"  gate activity (every decided day): {days} symbol-days recorded "
                f"({act.get('matured_days', 0)} matured{unsc_txt}); "
                f"fell back to naive on {fb} ({fb / days:.1%}); admitted: {adm_txt}"
            )
            lines.append(_admission_size_line(act))
        elif res.get("reason") in ("error", "ledger predates F3"):
            # A failed read is not "no rows" (batch review 31).
            lines.append(f"  gate activity: unavailable ({res.get('reason')})")
        else:
            lines.append("  gate activity: no gated_blend rows recorded in window yet")
        lock_line = _gate_lock_line(res.get("lock"), h)
        if lock_line:
            lines.append(lock_line)
    return "\n".join(lines)


def _admission_size_line(act: Dict[str, Any]) -> str:
    """How many models the gate admitted per day. The equal-weight shrink
    (``FORECAST_NAIVE_GATE_EQUAL_WEIGHT_SHRINK``) changes a gated forecast
    only on days with two or more admitted models, so this line says how
    often it can act at all. Percentages are of the days whose gate decision
    was recorded; rows with no recorded decision are reported, not guessed."""
    sizes = {int(k): int(v) for k, v in (act.get("admitted_size_counts") or {}).items()}
    recorded = sum(sizes.values())
    unrec = int(act.get("unrecorded_days") or 0)
    unrec_txt = f"; {unrec} rows with no recorded decision" if unrec else ""
    if not recorded:
        return f"  models admitted per day: no recorded gate decisions{unrec_txt}"
    parts = []
    for k in sorted(sizes):
        label = "naive (0)" if k == 0 else f"{k} model{'s' if k != 1 else ''}"
        parts.append(f"{label} {sizes[k]} ({sizes[k] / recorded:.1%})")
    multi = int(act.get("multi_model_days") or 0)
    line = (
        f"  models admitted per day: {', '.join(parts)}{unrec_txt}\n"
        f"  equal-weight shrink can act (>=2 admitted) on {multi} of {recorded} days "
        f"({multi / recorded:.1%}), {int(act.get('multi_model_symbols') or 0)} symbols"
    )
    sets = list((act.get("multi_model_sets") or {}).items())[:5]
    if sets:
        line += "; most common sets: " + ", ".join(f"{name} {n}" for name, n in sets)
    return line


def _fmt(value: Any, spec: str) -> str:
    if value is None:
        return "-"
    return format(value, spec)


def _num(value: Any, spec: str) -> str:
    """Format a possibly NaN/None number; NaN/None print as ``n/a`` at the
    same width."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        v = math.nan
    if not math.isfinite(v):
        width = "".join(ch for ch in spec.split(".")[0] if ch.isdigit())
        return format("n/a", f">{width}" if width else "")
    return format(v, spec)


def _pct(value: Any, width: int = 0, signed: bool = False) -> str:
    try:
        v = float(value)
    except (TypeError, ValueError):
        v = math.nan
    txt = "n/a" if not math.isfinite(v) else (f"{v * 100.0:+.1f}%" if signed else f"{v * 100.0:.1f}%")
    return format(txt, f">{width}") if width else txt


def _ratio_key(stats: Dict[str, Any]) -> float:
    try:
        f = float(stats.get("error_ratio"))
    except (TypeError, ValueError):
        return math.inf
    return f if math.isfinite(f) else math.inf


def _honest_lines(res: Dict[str, Any], show_thinned_table: bool = False) -> List[str]:
    """The honest-N block for one horizon (matched models, else own pairs)."""
    honest = res.get("honest")
    if not isinstance(honest, dict):
        return []
    h = res.get("horizon_days")
    lines: List[str] = []
    dedup = res.get("dedup") or {}
    if dedup:
        dropped = int(dedup.get("rows_read", 0)) - int(dedup.get("rows_after_collapse", 0))
        lines.append(
            f"  dedup: {dedup.get('rows_read', 0)} completed rows read, {dropped} duplicate "
            f"(symbol, model, ET day) rows collapsed to the latest"
        )
    block = honest.get("matched") or {}
    which = "MATCHED pairs"
    if not block:
        block = honest.get("own") or {}
        which = "each model's OWN pairs (no matched set)"
    if not block:
        lines.append(f"  HONEST N: (nothing to score: {honest.get('reason')})")
        return lines
    lines.append(
        f"  HONEST N on {which}, h={h} (daily origins overlap; symbols share a day; "
        f"n/a below {honest.get('min_dates')} dates / {honest.get('min_thinned_pairs')} thinned pairs; "
        f"HAR = DM-type test (EWC fixed-b), n/a below {honest.get('hac_min_dates')} dates):"
    )
    lines.append(
        "  indep ~ dates / h; thin = per-symbol origins >= h business days apart (thin win = wins / "
        "(wins + losses), ties = model error == naive error, excluded); HAR t / HAR p = DM-type test (EWC fixed-b), overlap-robust "
        "over ALL dates of the per-date mean |lnE model| - |lnE naive| (EWC variance, t_B; t > 0: "
        "model worse); nonov p = sign test on non-overlapping dates; err ratio = model / naive median "
        "|lnE| (< 1 beats naive; rows sorted by it, n/a last)"
    )
    lines.append(
        f"  {'model':<20}{'raw n':>7}{'dates':>7}{'indep':>7}{'thin n':>8}{'thin win':>9}{'ties':>6}"
        f"{'thin p':>8}{'HAR t':>7}{'HAR p':>8}{'nonov p':>8}{'err ratio':>10}"
    )
    for name in sorted(block, key=lambda m: (_ratio_key(block[m]), m)):
        s = block[name]
        th = s.get("thinned") or {}
        bd = s.get("by_date") or {}
        bn = s.get("by_date_non_overlapping") or {}
        lines.append(
            f"  {name:<20}{s['n']:>7}{s['n_dates']:>7}{_num(s.get('independent_windows_approx'), '>7.1f')}"
            f"{th.get('n', 0):>8}{_pct(th.get('win_share'), 9)}{th.get('ties', 0):>6}"
            f"{_num(th.get('sign_test_p'), '>8.2g')}{_num(bd.get('hac_t'), '>7.2f')}"
            f"{_num(bd.get('hac_p'), '>8.2g')}{_num(bn.get('sign_test_p'), '>8.2g')}"
            f"{_num(s.get('error_ratio'), '>10.3f')}"
        )
    lines.append("  direction vs constant predictors on the same pairs "
                 "(edge = hit - max(always up, always down); never vs 50%; "
                 f"n/a below {honest.get('min_dates')} non-overlapping dates):")
    lines.append(
        f"  {'model':<20}{'dir n':>7}{'real up':>9}{'hit':>8}{'always up':>11}{'always dn':>11}{'edge':>8}"
    )
    for name in sorted(block):
        d = block[name].get("direction") or {}
        lines.append(
            f"  {name:<20}{d.get('n', 0):>7}{_pct(d.get('realized_up_fraction'), 9)}"
            f"{_pct(d.get('hit_rate'), 8)}{_pct(d.get('always_up_hit_rate'), 11)}"
            f"{_pct(d.get('always_down_hit_rate'), 11)}{_pct(d.get('edge_vs_best_constant'), 8, signed=True)}"
        )
    reasons: List[str] = []
    for name in sorted(block):
        s = block[name]
        if s.get("error_ratio_reason"):
            reasons.append(f"{name} err ratio: {s['error_ratio_reason']}")
        for part in ("thinned", "by_date", "by_date_non_overlapping", "direction"):
            r = (s.get(part) or {}).get("reason")
            if r:
                reasons.append(f"{name} {part}: {r}")
        hr = (s.get("by_date") or {}).get("hac_reason")
        if hr and not (s.get("by_date") or {}).get("reason"):
            reasons.append(f"{name} HAR test: {hr}")
    for r in reasons[:12]:
        lines.append(f"  n/a: {r}")
    if len(reasons) > 12:
        lines.append(f"  n/a: ... {len(reasons) - 12} more (see --json)")
    gb = honest.get("gated_blend_fallback") or {}
    if gb.get("n"):
        lines.append(
            f"  gated_blend fallback to naive: gate_fallback=1 on {_pct(gb.get('fallback_flag_share'))} of "
            f"{gb.get('flag_n', 0)} matured rows with the flag; published price == naive on "
            f"{_pct(gb.get('equal_to_naive_share'))} of {gb.get('equal_naive_n', 0)}"
        )
    if show_thinned_table:
        tt = honest.get("thinned_table") or {}
        lines.append("  NON-OVERLAPPING matched pairs (per symbol, origins >= h business days apart):")
        if tt:
            lines.extend(_model_table(tt))
        else:
            lines.append("  (no thinned matched pairs)")
    return lines


def build_aci_report(
    horizons: Sequence[int],
    window_days: Optional[int] = None,
    db_path: Optional[str] = None,
    gamma: Optional[float] = None,
    alpha: Optional[float] = None,
) -> Dict[str, Any]:
    """Report-only ACI band comparison: one
    ``forecast_band_aci.aci_band_report`` per horizon over the matured
    ``monte_carlo`` rows ``ForecastTracker.mc_band_rows_frame`` reads (all
    symbols, last ``window_days``). Read-only; a horizon whose read fails
    carries ``reason`` and ``None`` coverages. Never raises."""
    from forecasting.forecast_band_aci import (
        ACI_DEFAULT_ALPHA,
        ACI_DEFAULT_GAMMA,
        aci_band_report,
    )
    from forecasting.forecast_tracker import (
        MC_BAND_CALIBRATION_MIN_INDEPENDENT,
        MC_BAND_CALIBRATION_MIN_ROWS,
        MC_BAND_CALIBRATION_WINDOW_DAYS,
        ForecastTracker,
        band_calibration_lookback_days,
    )
    from settings import settings

    window = int(window_days) if window_days is not None else int(settings.FORECAST_SKILL_WINDOW_DAYS)
    g = float(gamma) if gamma is not None else ACI_DEFAULT_GAMMA
    a = float(alpha) if alpha is not None else ACI_DEFAULT_ALPHA
    tracker = ForecastTracker(db_path=db_path, readonly=True)
    out: List[Dict[str, Any]] = []
    for h in horizons:
        # Same per-horizon pool the published calibration uses (a long
        # horizon needs a wider window to ever hold enough matured rows);
        # the read reaches back at least that far so the pool can fill.
        pool = band_calibration_lookback_days(
            MC_BAND_CALIBRATION_WINDOW_DAYS, int(h),
            MC_BAND_CALIBRATION_MIN_ROWS, MC_BAND_CALIBRATION_MIN_INDEPENDENT)
        read = tracker.mc_band_rows_frame(int(h), max(window, pool))
        frame = read.get("frame")
        if frame is None:
            res = aci_band_report([], int(h), alpha=a, gamma=g, window_days=pool)
            res["reason"] = read.get("reason") or res.get("reason")
        else:
            res = aci_band_report(frame, int(h), alpha=a, gamma=g, window_days=pool)
        res["rows_read"] = int(read.get("raw_rows") or 0)
        res["pool_window_days"] = int(pool)
        out.append(res)
    return {
        "window_days": window,
        "pool_window_days": MC_BAND_CALIBRATION_WINDOW_DAYS,  # floor; per-horizon value on each row
        "gamma": g,
        "target_alpha": a,
        "db_path": tracker._db_path,  # noqa: SLF001 -- report which ledger was read
        "horizons": out,
    }


def render_aci_text(report: Dict[str, Any]) -> str:
    target = 1.0 - float(report["target_alpha"])
    lines: List[str] = [
        f"Monte Carlo band coverage: raw vs published (split-conformal) vs ACI  "
        f"window={report['window_days']}d  target={target * 100:.0f}%  "
        f"gamma={report['gamma']:g}  ACI pool>={report['pool_window_days']}d per horizon  (report-only)",
        f"ledger: {report['db_path']}",
        f"  {'h':>4}{'n':>8}{'n_eff':>7}{'raw':>9}{'published':>11}{'ACI':>9}"
        f"{'alpha_T':>9}{'ACI k':>8}{'pub k':>8}",
    ]
    for res in report["horizons"]:
        h = res["horizon_days"]
        if res.get("reason"):
            lines.append(f"  {h:>4}  n/a -- {res['reason']} (rows read: {res.get('rows_read', 0)})")
            continue
        lines.append(
            f"  {h:>4}{res['n']:>8}{res['n_eff']:>7}{_pct(res['coverage_raw'], 9)}"
            f"{_pct(res['coverage_published'], 11)}{_pct(res['coverage_aci'], 9)}"
            f"{_num(res['final_alpha'], '>9.3f')}{_num(res['mean_aci_scale'], '>8.2f')}"
            f"{_num(res['mean_published_scale'], '>8.2f')}"
        )
    lines.append("  coverage on the same rows (those with an ACI band); k = mean widening factor;")
    lines.append("  alpha_T = ACI miscoverage level on the last day. Nothing here changes a band.")
    return "\n".join(lines)


def _json_safe(obj: Any) -> Any:
    """NaN/inf -> None so ``--json`` emits strict JSON (``forecasting.forecast_skill_report.json_safe``)."""
    from forecasting.forecast_skill_report import json_safe

    return json_safe(obj)


def render_text(report: Dict[str, Any], show_thinned_table: bool = False) -> str:
    lines: List[str] = [
        f"Forecast skill vs naive (log error)  window={report['window_days']}d  "
        f"min_price=${report['min_price']:.2f}",
        f"ledger: {report['db_path']}",
    ]
    for res in report["horizons"]:
        lines.append("")
        lines.append(f"== horizon {res['horizon_days']} trading days ==")
        models = res.get("models") or {}
        if not models:
            lines.append(f"  (no scored pairs: {res.get('reason')})")
        else:
            lines.append("  each model on its OWN days (not comparable across models):")
            lines.extend(_model_table(models))
        matched = res.get("matched")
        if isinstance(matched, dict):
            lines.extend(_matched_lines(matched))
        lines.extend(_honest_lines(res, show_thinned_table=show_thinned_table))
    return "\n".join(lines)


def _model_table(models: Dict[str, Any]) -> List[str]:
    lines = [
        f"  {'model':<20}{'n':>7}{'med|lnE|':>10}{'naive':>9}{'%beat':>8}"
        f"{'dir hit':>9}{'sign p':>10}"
    ]
    for name in sorted(models, key=lambda m: models[m]["median_abs_log_error"]):
        s = models[name]
        pct = s["pct_beating_naive"] * 100.0
        dir_hit = s["direction_hit_rate"] * 100.0 if s["direction_hit_rate"] is not None else None
        lines.append(
            f"  {name:<20}{s['n']:>7}{s['median_abs_log_error']:>10.4f}"
            f"{s['naive_median_abs_log_error']:>9.4f}{pct:>7.1f}%"
            f"{_fmt(dir_hit, '>8.1f')}{'%' if dir_hit is not None else ' '}"
            f"{_fmt(s['sign_test_p'], '>10.2g')}"
        )
    return lines


def _matched_lines(matched: Dict[str, Any]) -> List[str]:
    """The matched-subset table: every model on the SAME (symbol, day) rows."""
    compared = matched.get("models_compared") or []
    lines = [
        f"  MATCHED: {matched.get('n_common_days', 0)} (symbol, day) pairs where all of "
        f"[{', '.join(compared) or '-'}] and naive matured:"
    ]
    models = matched.get("models") or {}
    if models:
        lines.extend(_model_table(models))
    else:
        lines.append(f"  (no matched pairs: {matched.get('reason')})")
    for name, why in (matched.get("excluded_models") or {}).items():
        lines.append(f"  excluded from the match: {name} -- {why}")
    return lines


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--horizon", type=int, action="append",
                        help="Horizon in trading days (repeatable). Default: 10 30 60 90.")
    parser.add_argument("--window-days", type=int, default=None,
                        help="Rolling window in calendar days (default: FORECAST_SKILL_WINDOW_DAYS).")
    parser.add_argument("--min-price", type=float, default=1.0,
                        help="Exclude pairs whose naive (price-at-forecast) is below this (default 1.0).")
    parser.add_argument("--db", default=None, help="SQLite path (default: the platform ledger).")
    parser.add_argument("--json", action="store_true", help="Emit JSON instead of a table.")
    parser.add_argument("--gate", action="store_true",
                        help="F3: blend vs gated_blend vs naive side-by-side, plus gate activity.")
    parser.add_argument("--models", default=None,
                        help="Comma-separated models for the matched table (default: automatic).")
    parser.add_argument("--no-honest", action="store_true",
                        help="Skip the honest-N block (thinned pairs, by-date tests, direction baseline).")
    parser.add_argument("--non-overlapping", action="store_true",
                        help="Also print the model table on matched pairs thinned to origins >= h days apart.")
    parser.add_argument("--aci", action="store_true",
                        help="Report-only: Monte Carlo band coverage raw vs published vs Adaptive Conformal Inference.")
    parser.add_argument("--aci-gamma", type=float, default=None, help="ACI step size (default 0.005).")
    parser.add_argument("--aci-alpha", type=float, default=None, help="ACI target miscoverage (default 0.10).")
    args = parser.parse_args(argv)
    models = [m.strip() for m in args.models.split(",") if m.strip()] if args.models else None

    if args.gate:
        report = build_gate_report(
            args.horizon or DEFAULT_HORIZONS,
            window_days=args.window_days,
            min_price=args.min_price,
            db_path=args.db,
        )
        print(json.dumps(report, indent=2, default=str) if args.json else render_gate_text(report))
        return 0

    if args.aci:
        report = build_aci_report(
            args.horizon or DEFAULT_HORIZONS,
            window_days=args.window_days,
            db_path=args.db,
            gamma=args.aci_gamma,
            alpha=args.aci_alpha,
        )
        print(json.dumps(_json_safe(report), indent=2, default=str) if args.json else render_aci_text(report))
        return 0

    report = build_report(
        args.horizon or DEFAULT_HORIZONS,
        window_days=args.window_days,
        min_price=args.min_price,
        db_path=args.db,
        models=models,
        honest=not args.no_honest,
    )
    if args.json:
        print(json.dumps(_json_safe(report), indent=2, default=str))
    else:
        print(render_text(report, show_thinned_table=args.non_overlapping))
    return 0


if __name__ == "__main__":
    from scripts._bootstrap import bootstrap

    bootstrap()
    sys.exit(main())
