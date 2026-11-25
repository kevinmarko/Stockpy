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
overlap-robust HAR t-test over the per-date mean log-error difference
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

Usage::

    python scripts/forecast_skill_report.py                      # all horizons
    python scripts/forecast_skill_report.py --horizon 10 --window-days 365
    python scripts/forecast_skill_report.py --json
    python scripts/forecast_skill_report.py --models arima,monte_carlo,monte_carlo_median,blend
    python scripts/forecast_skill_report.py --gate               # F3 side-by-side
    python scripts/forecast_skill_report.py --horizon 10 --non-overlapping
"""
from __future__ import annotations

import argparse
import json
import math
import sys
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
    """
    from forecasting.forecast_tracker import ForecastTracker
    from settings import settings

    window = int(window_days) if window_days is not None else int(settings.FORECAST_SKILL_WINDOW_DAYS)
    tracker = ForecastTracker(db_path=db_path, readonly=True)
    results = []
    for h in horizons:
        res = tracker.skill_vs_naive(int(h), window, min_price=min_price)
        res["matched"] = tracker.matched_skill_vs_naive(
            int(h), window, models=models, min_price=min_price,
        )
        if honest:
            res.update(_honest_for_horizon(tracker, int(h), window, res["matched"], min_price))
        results.append(res)
    return {
        "window_days": window,
        "min_price": float(min_price),
        "db_path": tracker._db_path,  # noqa: SLF001 -- report which ledger was read
        "horizons": results,
    }


def _honest_for_horizon(tracker: Any, h: int, window: int, matched: Dict[str, Any],
                        min_price: float) -> Dict[str, Any]:
    """``{"dedup", "honest"}`` for one horizon. Never raises (CONSTRAINT #6)."""
    from forecasting.forecast_skill_honest_n import honest_n_report

    loaded = tracker.completed_rows_frame(h, window)
    out: Dict[str, Any] = {
        "dedup": {"rows_read": loaded["raw_rows"], "rows_after_collapse": loaded["collapsed_rows"]},
    }
    try:
        out["honest"] = honest_n_report(
            loaded["frame"], h,
            matched_models=matched.get("models_compared") or None,
            min_price=min_price,
        )
    except Exception as exc:  # a report section never kills the report
        out["honest"] = {"reason": f"error: {type(exc).__name__}", "own": {}, "matched": {}}
    if loaded.get("reason") and not out["honest"].get("reason"):
        out["honest"]["reason"] = loaded["reason"]
    return out


def build_gate_report(
    horizons: Sequence[int],
    window_days: Optional[int] = None,
    min_price: float = 1.0,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """F3 side-by-side: one ``ForecastTracker.gate_side_by_side`` result per
    horizon, plus the gate settings in force. Read-only."""
    from forecasting.forecast_tracker import ForecastTracker
    from settings import settings

    window = int(window_days) if window_days is not None else int(settings.FORECAST_SKILL_WINDOW_DAYS)
    tracker = ForecastTracker(db_path=db_path, readonly=True)
    return {
        "window_days": window,
        "min_price": float(min_price),
        "db_path": tracker._db_path,  # noqa: SLF001 -- report which ledger was read
        "gate_enabled": bool(getattr(settings, "FORECAST_NAIVE_GATE_ENABLED", False)),
        "gate_min_improvement": float(getattr(settings, "FORECAST_NAIVE_GATE_MIN_IMPROVEMENT", 0.005)),
        "gate_min_obs": int(getattr(settings, "FORECAST_NAIVE_GATE_MIN_OBS", 60)),
        "horizons": [
            tracker.gate_side_by_side(int(h), window, min_price=min_price) for h in horizons
        ],
    }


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
            lines.append(
                f"  gate activity: {days} symbol-days recorded ({act.get('matured_days', 0)} matured); "
                f"fell back to naive on {fb} ({fb / days:.1%}); admitted: {adm_txt}"
            )
        else:
            lines.append("  gate activity: no gated_blend rows recorded in window yet")
    return "\n".join(lines)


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
        f"HAR test n/a below {honest.get('hac_min_dates')} dates):"
    )
    lines.append(
        "  indep ~ dates / h; thin = per-symbol origins >= h business days apart (thin win = wins / "
        "(wins + losses), ties = model error == naive error, excluded); HAR t / HAR p = overlap-robust "
        "test over ALL dates of the per-date mean |lnE model| - |lnE naive| (EWC variance, t_B; t > 0: "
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


def _json_safe(obj: Any) -> Any:
    """NaN/inf -> None so ``--json`` emits strict JSON."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    return obj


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
