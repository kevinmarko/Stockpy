"""
scripts/garch_vol_qlike_report.py
=================================
Measurement-only, walk-forward comparison of h-day volatility (variance)
forecasts: GJR-GARCH(1,1)-t vs EWMA RiskMetrics vs a 20-day sample std, scored
with the QLIKE loss. Changes no forecast, setting, ledger row or file.

HEAVY: one GJR-GARCH fit per ``--refit-every`` sessions per symbol (years of
daily bars = hundreds of ``arch`` fits per symbol). Run it in a cloud session,
not on the 16 GB Mac.

Method
------
* **Bars** come OFFLINE from the FMP bar store (``data/eod_bar_store.py``,
  ``read(..., allow_fetch=False)``, dividend-adjusted variant, the same one the
  forecasters use). A symbol the store cannot serve is reported ``unavailable``
  with the store's reason; nothing is fetched and yfinance is never touched.
* **Origins.** At origin ``t`` only closes ``<= t`` are used for the forecast.
  The realized proxy is ``RV = sum of squared daily log returns over t+1..t+h``.
* **Forecasts of the h-day variance** (log-return units):
  - *GJR-GARCH-t*: ``GarchVolatilityEstimator.estimate_gjr_garch_fit`` is refit
    every ``--refit-every`` sessions; between refits the LAST fit's term
    structure is reused as is (stale by up to ``refit_every - 1`` sessions).
    ``term_structure[h]`` is an annualized vol whose square over 252 is the
    MEAN daily variance over the next h days (``forecasting_engine`` turns it
    into ``sigma_daily = annual / sqrt(252)`` and scales by ``sqrt(h)``). So
    ``variance_h = h * (annual / sqrt(252)) ** 2``, exactly that daily sigma
    compounded over h days. The estimator clamps annual vol to [0.02, 3.0].
    Its fit sees simple (pct-change) returns, this report scores log returns:
    a negligible difference at daily scale. Origins whose fit fell back to the
    20-day std (``fitted=False``) or returned nothing are COUNTED separately
    and excluded from GARCH scoring, never scored as GARCH.
  - *EWMA RiskMetrics*: ``s2_t = l * s2_{t-1} + (1 - l) * r_t^2`` (``l=0.94``),
    seeded with the mean squared return of the first (up to) 20 returns of the
    history it is given; ``variance_h = h * s2_t``.
  - *20-day sample std*: ``variance_h = h * var(last 20 log returns, ddof=1)``.
* **Loss.** QLIKE ``= RV/f - ln(RV/f) - 1`` (Patton 2011): 0 iff ``f == RV``,
  positive otherwise, robust to the noisy RV proxy. Origins with ``RV < 1e-12``
  or any non-finite / non-positive input are dropped and counted.
* **Comparison.** Per model and horizon, mean QLIKE on the COMMON sample (the
  origins where all three models were scored), with ``n`` origins. For
  GARCH-vs-EWMA and GARCH-vs-std: the by-date mean over symbols of
  ``QLIKE_garch - QLIKE_other`` (negative = GARCH better) is fed to
  ``forecasting.forecast_skill_honest_n.har_t_test`` (the DM-type test, EWC
  fixed-b, overlap-robust); it is n/a with a reason when dates are too few.

Usage::

    python scripts/garch_vol_qlike_report.py --symbols SPY,QQQ --horizons 1,10
    python scripts/garch_vol_qlike_report.py --symbols SPY --start 2022-01-01 --json
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

TRADING_DAYS = 252.0
EWMA_LAMBDA = 0.94
STD_WINDOW = 20
EWMA_SEED_N = 20
RV_FLOOR = 1e-12
DEFAULT_HORIZONS = (1, 10)
DEFAULT_REFIT_EVERY = 5
DEFAULT_MIN_HISTORY = 252
MODELS = ("garch", "ewma", "std20")
BAR_VARIANT = "dividend-adjusted"  # == data.eod_bar_store.RETURNS_VARIANT

# A fit function maps (closes up to t, horizons) -> the estimator's fit dict or None.
FitFn = Callable[[pd.Series, Sequence[int]], Optional[Dict[str, Any]]]


# ---------------------------------------------------------------------------
# Pure core
# ---------------------------------------------------------------------------

def log_returns(closes: Sequence[float]) -> np.ndarray:
    """Daily log returns of ``closes`` (length n-1). Non-positive or
    non-finite closes give NaN returns (never a fabricated value)."""
    c = np.asarray(list(closes), dtype=float)
    if c.size < 2:
        return np.empty(0, dtype=float)
    with np.errstate(divide="ignore", invalid="ignore"):
        r = np.log(c[1:] / c[:-1])
    bad = ~np.isfinite(r)
    r[bad] = np.nan
    return r


def qlike(rv: float, f: float) -> float:
    """Patton (2011) QLIKE ``RV/f - ln(RV/f) - 1``; NaN unless both are
    finite and positive. Zero iff ``f == rv``."""
    try:
        rv, f = float(rv), float(f)
    except (TypeError, ValueError):
        return float("nan")
    if not (math.isfinite(rv) and math.isfinite(f)) or rv <= 0.0 or f <= 0.0:
        return float("nan")
    x = rv / f
    return float(x - math.log(x) - 1.0)


def ewma_var(returns: Sequence[float], lam: float = EWMA_LAMBDA) -> float:
    """RiskMetrics one-step variance after the last return:
    ``s2_t = lam * s2_{t-1} + (1 - lam) * r_t^2``, seeded (as ``s2_{-1}``)
    with the mean squared return of the first ``EWMA_SEED_N`` returns.
    NaN for an empty or non-finite series."""
    r = np.asarray(list(returns), dtype=float)
    if r.size == 0 or not np.isfinite(r).all():
        return float("nan")
    s2 = float(np.mean(r[:EWMA_SEED_N] ** 2))
    for x in r:
        s2 = lam * s2 + (1.0 - lam) * float(x) * float(x)
    return float(s2)


def std_var(returns: Sequence[float], window: int = STD_WINDOW) -> float:
    """Sample variance (ddof=1) of the last ``window`` returns; NaN if fewer."""
    r = np.asarray(list(returns), dtype=float)[-window:]
    if r.size < window or window < 2 or not np.isfinite(r).all():
        return float("nan")
    return float(np.var(r, ddof=1))


def garch_h_variance(term_structure: Optional[Dict[int, float]], h: int) -> float:
    """h-day variance from the estimator's annualized term structure:
    ``h * (annual_vol / sqrt(252)) ** 2`` (the same daily sigma
    ``forecasting_engine`` uses, compounded over h days)."""
    if not term_structure:
        return float("nan")
    v = term_structure.get(int(h))
    if v is None:
        return float("nan")
    try:
        v = float(v)
    except (TypeError, ValueError):
        return float("nan")
    if not math.isfinite(v) or v <= 0.0:
        return float("nan")
    return float(h) * (v / math.sqrt(TRADING_DAYS)) ** 2


def forecasts_for_origin(closes_upto_t: Sequence[float], horizons: Sequence[int],
                         garch_term_structure: Optional[Dict[int, float]] = None,
                         lam: float = EWMA_LAMBDA, std_window: int = STD_WINDOW
                         ) -> Dict[str, Dict[int, float]]:
    """``{model: {h: variance}}`` at one origin from closes ``<= t`` ONLY.
    ``garch_term_structure`` is the (possibly stale) fit being reused; the
    GARCH entries are NaN when it is None."""
    r = log_returns(closes_upto_t)
    ew, sd = ewma_var(r, lam), std_var(r, std_window)
    out: Dict[str, Dict[int, float]] = {"garch": {}, "ewma": {}, "std20": {}}
    for h in horizons:
        h = int(h)
        out["garch"][h] = garch_h_variance(garch_term_structure, h)
        out["ewma"][h] = h * ew
        out["std20"][h] = h * sd
    return out


def realized_variance(closes: Sequence[float], i: int, h: int) -> float:
    """``sum r_{i+1..i+h}^2`` for origin index ``i`` (NaN when it would run
    past the data or any return is non-finite)."""
    c = np.asarray(list(closes), dtype=float)
    if i < 0 or h < 1 or i + h > c.size - 1:
        return float("nan")
    r = log_returns(c[i:i + h + 1])
    if r.size != h or not np.isfinite(r).all():
        return float("nan")
    return float(np.sum(r ** 2))


def default_fit_fn(closes: pd.Series, horizons: Sequence[int]) -> Optional[Dict[str, Any]]:
    """The production estimator on a Close-only frame (it reads only Close;
    the other required columns are filled with Close / 1 so ``sanitize_ohlcv``
    keeps every row)."""
    from volatility.garch import GarchVolatilityEstimator

    df = pd.DataFrame({"Open": closes, "High": closes, "Low": closes, "Close": closes,
                       "Volume": 1.0})
    return GarchVolatilityEstimator().estimate_gjr_garch_fit(df, horizons=list(horizons))


def walk_symbol(closes: pd.Series, horizons: Sequence[int], *, refit_every: int = DEFAULT_REFIT_EVERY,
                start: Optional[str] = None, end: Optional[str] = None,
                min_history: int = DEFAULT_MIN_HISTORY, fit_fn: Optional[FitFn] = None,
                lam: float = EWMA_LAMBDA) -> Dict[str, Any]:
    """Walk-forward one symbol. Returns ``{"records": [...], "counts": {...}}``.

    A record is one origin x horizon with ``date``, ``h``, ``rv``, the three
    forecasts, ``garch_fitted`` and the three QLIKEs (NaN where a model was
    not scored). ``counts`` holds dropped-origin tallies per horizon. Every
    forecast at origin index ``i`` reads ``closes.iloc[:i + 1]`` only."""
    horizons = sorted({int(h) for h in horizons})
    fit_fn = fit_fn or default_fit_fn
    refit_every = max(1, int(refit_every))
    c = closes.dropna()
    c = c[c > 0].sort_index()
    n = len(c)
    vals = c.to_numpy(dtype=float)
    lo = pd.Timestamp(start) if start else None
    hi = pd.Timestamp(end) if end else None
    records: List[Dict[str, Any]] = []
    counts = {h: {"origins": 0, "dropped_rv": 0, "dropped_nonfinite": 0, "garch_fallback": 0,
                  "garch_unavailable": 0, "scored": 0} for h in horizons}
    fit: Optional[Dict[str, Any]] = None
    since_fit = refit_every  # force a fit at the first origin
    for i in range(max(min_history, STD_WINDOW + 1), n - 1):
        date = c.index[i]
        if (lo is not None and date < lo) or (hi is not None and date > hi):
            continue
        if since_fit >= refit_every:
            try:
                fit = fit_fn(c.iloc[:i + 1], horizons)
            except Exception:  # noqa: BLE001 - a failed fit is "unavailable", never a crash
                fit = None
            since_fit = 0
        since_fit += 1
        fitted = bool(fit and fit.get("fitted"))
        ts = (fit or {}).get("term_structure") if fitted else None
        fc = forecasts_for_origin(vals[:i + 1], horizons, ts, lam)
        for h in horizons:
            cnt = counts[h]
            if i + h > n - 1:
                continue
            cnt["origins"] += 1
            rv = realized_variance(vals, i, h)
            f = {m: fc[m][h] for m in MODELS}
            if not math.isfinite(rv):
                cnt["dropped_nonfinite"] += 1
                continue
            if rv < RV_FLOOR:
                cnt["dropped_rv"] += 1
                continue
            if fit is None:
                cnt["garch_unavailable"] += 1
                continue
            if not fitted:
                cnt["garch_fallback"] += 1
                continue
            if not all(math.isfinite(f[m]) and f[m] > 0.0 for m in MODELS):
                cnt["dropped_nonfinite"] += 1
                continue
            cnt["scored"] += 1
            records.append({"date": date, "h": h, "rv": rv, "garch_fitted": True,
                            **{f"f_{m}": f[m] for m in MODELS},
                            **{f"q_{m}": qlike(rv, f[m]) for m in MODELS}})
    return {"records": records, "counts": counts}


def summarize(per_symbol: Dict[str, Dict[str, Any]], horizons: Sequence[int]) -> Dict[str, Any]:
    """Pool symbol walks into per-horizon mean QLIKE and DM-type tests."""
    from forecasting.forecast_skill_honest_n import har_t_test

    out: Dict[str, Any] = {}
    for h in sorted({int(x) for x in horizons}):
        rows = []
        tot = {"origins": 0, "dropped_rv": 0, "dropped_nonfinite": 0, "garch_fallback": 0,
               "garch_unavailable": 0, "scored": 0}
        for sym, res in per_symbol.items():
            for k in tot:
                tot[k] += int(res["counts"].get(h, {}).get(k, 0))
            for r in res["records"]:
                if r["h"] == h:
                    rows.append({**r, "symbol": sym})
        block: Dict[str, Any] = {"counts": tot, "n_origins": len(rows), "mean_qlike": {}, "tests": {}}
        if not rows:
            block["reason"] = "no scored origins"
            out[str(h)] = block
            continue
        df = pd.DataFrame(rows)
        for m in MODELS:
            block["mean_qlike"][m] = float(df[f"q_{m}"].mean())
        for other, label in (("ewma", "garch_vs_ewma"), ("std20", "garch_vs_std20")):
            d = (df["q_garch"] - df[f"q_{other}"]).groupby(df["date"]).mean().sort_index()
            har = har_t_test(list(d.to_numpy()), h)
            block["tests"][label] = {
                "mean_diff": float(d.mean()), "n_dates": int(d.size),
                "t": har["t"], "p": har["p"], "dof": har["dof"], "reason": har["reason"],
                "method": "DM-type test (EWC fixed-b); diff = QLIKE garch - QLIKE other, < 0: GARCH better",
            }
        out[str(h)] = block
    return out


# ---------------------------------------------------------------------------
# Offline bar reader (the only I/O)
# ---------------------------------------------------------------------------

def read_closes(symbols: Sequence[str], end: Optional[str] = None, *, store: Any = None
                ) -> Tuple[Dict[str, pd.Series], Dict[str, str]]:
    """``(closes by symbol, unavailable reason by symbol)`` from the bar store,
    never fetching (``allow_fetch=False``); ``end`` defaults to each symbol's
    own ``checked_through``."""
    from data import eod_bar_store as ebs

    frames: Dict[str, pd.Series] = {}
    unavailable: Dict[str, str] = {}
    if store is None:
        if not ebs.store_enabled():
            return {}, {s: "EOD_BAR_STORE_ENABLED is off" for s in symbols}
        store = ebs.get_store()
        path = getattr(store, "db_path", None)
        if path is None or not Path(path).exists():
            why = getattr(store, "unavailable_reason", None) or f"bar store file not found: {path}"
            return {}, {s: f"bar store unavailable: {why}" for s in symbols}
    for s in symbols:
        sym = s.strip().upper()
        try:
            cov = store.coverage(BAR_VARIANT, sym)
            if cov is None:
                unavailable[sym] = "not in the bar store (no stored bars)"
                continue
            e = end or cov.checked_through
            if not e:
                unavailable[sym] = "bar store has no checked_through date"
                continue
            frame = store.read(sym, BAR_VARIANT, None, e, allow_fetch=False)
        except (ebs.EodBarsUnavailable, sqlite3.Error) as exc:
            unavailable[sym] = f"bar store: {exc}"
            continue
        close = frame["Close"].dropna() if frame is not None and "Close" in frame else pd.Series(dtype=float)
        if close.empty:
            unavailable[sym] = "bar store returned no Close bars"
            continue
        frames[sym] = close
    return frames, unavailable


def build_report(symbols: Sequence[str], horizons: Sequence[int], *, start: Optional[str] = None,
                 end: Optional[str] = None, refit_every: int = DEFAULT_REFIT_EVERY,
                 min_history: int = DEFAULT_MIN_HISTORY, store: Any = None,
                 fit_fn: Optional[FitFn] = None) -> Dict[str, Any]:
    closes, unavailable = read_closes(symbols, end, store=store)
    per_symbol = {s: walk_symbol(c, horizons, refit_every=refit_every, start=start, end=end,
                                 min_history=min_history, fit_fn=fit_fn)
                  for s, c in closes.items()}
    return {"horizons": sorted({int(h) for h in horizons}), "refit_every": int(refit_every),
            "start": start, "end": end, "min_history": int(min_history),
            "symbols_scored": sorted(per_symbol), "unavailable": unavailable,
            "results": summarize(per_symbol, horizons),
            "note": "QLIKE (Patton 2011) on RV = sum of squared log returns over t+1..t+h; "
                    "mean QLIKE on the common sample; tests are DM-type (EWC fixed-b)."}


def render_text(rep: Dict[str, Any]) -> str:
    lines = [f"GARCH vs EWMA vs std20 volatility QLIKE (refit every {rep['refit_every']}; "
             f"lower QLIKE is better; DM-type test (EWC fixed-b) on by-date mean differences)"]
    for s, why in sorted(rep["unavailable"].items()):
        lines.append(f"  {s}: unavailable - {why}")
    for h, b in rep["results"].items():
        c = b["counts"]
        lines.append(f"  h={h}: {b['n_origins']} scored origins ({c['origins']} seen; dropped RV<1e-12 "
                     f"{c['dropped_rv']}, non-finite {c['dropped_nonfinite']}; GARCH fell back "
                     f"{c['garch_fallback']}, unavailable {c['garch_unavailable']})")
        if not b["mean_qlike"]:
            lines.append(f"    n/a: {b.get('reason')}")
            continue
        lines.append("    mean QLIKE: " + "  ".join(f"{m}={b['mean_qlike'][m]:.4f}" for m in MODELS))
        for name, t in b["tests"].items():
            t_s = "n/a" if t["t"] is None or not math.isfinite(t["t"]) else f"t={t['t']:.2f} p={t['p']:.3g}"
            extra = f" ({t['reason']})" if t["reason"] else ""
            lines.append(f"    {name}: mean diff {t['mean_diff']:+.4f} over {t['n_dates']} dates, "
                         f"DM-type {t_s}{extra}")
    return "\n".join(lines)


def _ints(text: str) -> List[int]:
    return [int(x) for x in text.split(",") if x.strip()]


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--symbols", required=True, help="Comma-separated tickers (read from the bar store).")
    ap.add_argument("--start", default=None, help="First origin date (YYYY-MM-DD).")
    ap.add_argument("--end", default=None, help="Last bar date; default each symbol's checked_through.")
    ap.add_argument("--horizons", default=",".join(map(str, DEFAULT_HORIZONS)))
    ap.add_argument("--refit-every", type=int, default=DEFAULT_REFIT_EVERY)
    ap.add_argument("--min-history", type=int, default=DEFAULT_MIN_HISTORY)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    rep = build_report([s for s in args.symbols.split(",") if s.strip()], _ints(args.horizons),
                       start=args.start, end=args.end, refit_every=args.refit_every,
                       min_history=args.min_history)
    if args.json:
        from forecasting.forecast_skill_report import json_safe
        print(json.dumps(json_safe(rep), indent=2, default=str))
    else:
        print(render_text(rep))
    return 0


if __name__ == "__main__":
    from scripts._bootstrap import bootstrap

    bootstrap()
    raise SystemExit(main())
