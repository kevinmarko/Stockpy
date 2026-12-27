"""
validation/lab_forecast.py
==========================
Pure rules for the two forecast replays:

* **F1** (``docs/experiments/f1_volatility.md``): do HAR, EWMA or a
  HAR + GJR blend forecast a stock's next-5-day variance better than the live
  GJR-GARCH estimate?
* **F2** (``docs/experiments/f2_bands.md``): does adaptive conformal inference
  bring the 90% Monte Carlo price band closer to 90% coverage than the band
  published today?

Every choice here is the one fixed in those files, including their dated notes
of 2026-12-23 and 2026-12-27, written before any price data was read. No database, no
network. Everything computed for day ``t`` uses data up to ``t`` only (and,
for feedback, outcomes that fell due before ``t``);
``tests/test_lab_forecast.py`` pins that with perturbation tests.
"""
from __future__ import annotations

import math
import statistics
import warnings
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

TRADING_DAYS = 252.0

#: CALENDAR days of closes a GJR fit and the Monte Carlo drift see, the fit day
#: included: the window the daemon serves (``data/bars_window.py``; 344 to 351
#: sessions). Fixed here, not read from settings, so a later settings change
#: cannot move a registered study. It was 504 SESSIONS until the amendment of
#: 2026-12-27.
GARCH_WINDOW_DAYS = 504
#: The production estimator's floors (``volatility/garch.py``).
GARCH_MIN_CLOSES = 22
GARCH_MIN_RETURNS = 10
#: The production estimator's annualized-vol clamp.
VOL_CLAMP = (0.02, 3.0)
FALLBACK_WINDOW = 20

#: Earlier daily returns a name needs before it is scored.
MIN_HISTORY = 252
EWMA_LAMBDA = 0.94
EWMA_SEED_N = 20
HAR_WEEK = 5
HAR_MONTH = 22
HAR_MIN_TRAIN = 100
BLEND_LOOKBACK = 250
RV_FLOOR = 1e-12
#: Below this a standard deviation is degenerate (repo convention).
DEGENERATE_STD = 1e-12

F1_BASELINE = "gjr"
F1_CANDIDATES = ("har", "ewma", "blend")
F1_MODELS = (F1_BASELINE,) + F1_CANDIDATES
F1_ALPHA = 0.05 / len(F1_CANDIDATES)
F1_HORIZON = 5
F1_EXPLORATORY_HORIZON = 10

NOMINAL = 0.90
ACI_GAMMA = 0.005
ACI_BOUNDS = (0.01, 0.30)
F2_HORIZON = 10
F2_EXPLORATORY_HORIZON = 30
F2_ALPHA = 0.05
HIGH_YIELD = 0.06
GROUPS = ("high_yield", "payer", "non_payer")
MIN_GROUP_BANDS = 250
WIDTH_GUARD = 1.25
BLOCK_ORIGINS = 6
N_DRAWS = 10_000
SEED = 20261125

_NORMAL = statistics.NormalDist()
Z90 = _NORMAL.inv_cdf(0.5 + NOMINAL / 2.0)


# ---------------------------------------------------------------------------
# Returns and the simple estimators
# ---------------------------------------------------------------------------

def log_returns(closes: np.ndarray) -> np.ndarray:
    """Daily log returns aligned with ``closes`` (position 0 is NaN)."""
    c = np.asarray(closes, dtype=float)
    out = np.full(c.size, np.nan)
    if c.size > 1:
        out[1:] = np.log(c[1:] / c[:-1])
    return out


def forward_rv(r: np.ndarray, h: int) -> np.ndarray:
    """``rv[t] = sum r_{t+1..t+h}^2`` (NaN where the window runs past the data)."""
    out = np.full(r.size, np.nan)
    if r.size > h:
        sq = r ** 2
        windows = np.lib.stride_tricks.sliding_window_view(sq[1:], h)
        out[: windows.shape[0]] = windows.sum(axis=1)
    return out


def trailing_mean(x: np.ndarray, window: int) -> np.ndarray:
    """Mean of the last ``window`` values ending at each position."""
    out = np.full(x.size, np.nan)
    if x.size >= window:
        out[window - 1:] = np.lib.stride_tricks.sliding_window_view(x, window).mean(axis=1)
    return out


def ewma_next_var(r: np.ndarray, lam: float = EWMA_LAMBDA) -> np.ndarray:
    """RiskMetrics one-day variance after each day, seeded with the mean of the
    first :data:`EWMA_SEED_N` squared returns. NaN until the seed is complete."""
    out = np.full(r.size, np.nan)
    if r.size <= EWMA_SEED_N:
        return out
    s2 = float(np.mean(r[1:EWMA_SEED_N + 1] ** 2))
    for i in range(1, r.size):
        s2 = lam * s2 + (1.0 - lam) * float(r[i]) ** 2
        if i >= EWMA_SEED_N:
            out[i] = s2
    return out


def qlike(rv: np.ndarray, f: np.ndarray) -> np.ndarray:
    """Patton (2011) ``RV/F - ln(RV/F) - 1``; NaN unless both are positive."""
    rv = np.asarray(rv, dtype=float)
    f = np.asarray(f, dtype=float)
    ok = np.isfinite(rv) & np.isfinite(f) & (rv >= RV_FLOOR) & (f > 0)
    out = np.full(rv.shape, np.nan)
    x = rv[ok] / f[ok]
    out[ok] = x - np.log(x) - 1.0
    return out


def month_start_positions(dates: pd.DatetimeIndex) -> List[int]:
    """Positions of the first bar of each calendar month."""
    if len(dates) == 0:
        return []
    key = dates.year * 12 + dates.month
    return [0] + [i for i in range(1, len(dates)) if key[i] != key[i - 1]]


def window_start(dates: pd.DatetimeIndex, pos: int) -> int:
    """Position of the first bar the live engine would read on ``dates[pos]``:
    the first one dated on or after that day minus :data:`GARCH_WINDOW_DAYS`
    calendar days (``HistoricalStore._bars_lookback_cutoff``)."""
    return int(dates.searchsorted(dates[pos] - pd.Timedelta(days=GARCH_WINDOW_DAYS), side="left"))


# ---------------------------------------------------------------------------
# GJR-GARCH: the live estimator (F1 refits at every origin, F2 monthly)
# ---------------------------------------------------------------------------

def fit_gjr(scaled_returns: np.ndarray) -> Optional[Dict[str, float]]:
    """The production model (``volatility/garch.py``: GJR-GARCH(1,1), constant
    mean, Student-t) on returns already scaled by 100. None when the fit fails
    or does not converge. ``backcast`` is the starting variance that arch's
    ``forecast()`` (the call the live estimator publishes from) uses: from the
    residuals about the FITTED mean, not the one the optimizer started with."""
    from arch import arch_model

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            model = arch_model(scaled_returns, vol="GARCH", p=1, o=1, q=1, dist="t")
            res = model.fit(update_freq=0, disp="off")
            if int(getattr(res, "convergence_flag", 0)) != 0:
                return None
            p = res.params
            out = {"mu": float(p["mu"]), "omega": float(p["omega"]), "alpha": float(p["alpha[1]"]),
                   "gamma": float(p["gamma[1]"]), "beta": float(p["beta[1]"]),
                   "backcast": float(model.volatility.backcast(scaled_returns - float(p["mu"])))}
    except Exception:  # noqa: BLE001 -- a failed fit takes the production fallback
        return None
    return out if all(math.isfinite(v) for v in out.values()) else None


@dataclass
class GjrPath:
    """Per position: the next day's variance (in %^2), the constant and the
    persistence that carry it forward. ``fitted`` is False where the production
    20-day fallback applies (flat variance)."""

    next_var: np.ndarray
    omega: np.ndarray
    persistence: np.ndarray
    fitted: np.ndarray

    def horizon_variance(self, h: int) -> np.ndarray:
        """h-day variance in log-return units, exactly as the live forecast uses
        it: ``h * (clamped annual vol / sqrt(252)) ** 2``."""
        step = self.next_var.copy()
        total = step.copy()
        for _ in range(int(h) - 1):
            step = self.omega + self.persistence * step
            total = total + step
        annual = np.sqrt(total / h) * math.sqrt(TRADING_DAYS) / 100.0
        annual = np.clip(annual, *VOL_CLAMP)  # NaN stays NaN
        return h * annual ** 2 / TRADING_DAYS


def _empty_path(n: int) -> GjrPath:
    return GjrPath(*(np.full(n, np.nan) for _ in range(3)), np.zeros(n, dtype=bool))


def _simple_returns_pct(c: np.ndarray) -> np.ndarray:
    x = np.full(c.size, np.nan)
    x[1:] = (c[1:] / c[:-1] - 1.0) * 100.0  # simple returns, as production
    return x


def _fit_and_filter(path: GjrPath, x: np.ndarray, dates: pd.DatetimeIndex, m0: int, m1: int,
                    stats: Optional[Dict[str, int]],
                    fit: Callable[[np.ndarray], Optional[Dict[str, float]]]) -> None:
    """Fit on the live window ending at ``m0`` (:func:`window_start`) and fill ``path``
    for positions ``m0 .. m1 - 1`` with those parameters held."""
    lo = window_start(dates, m0) + 1  # the window's first close has no return
    window = x[lo:m0 + 1]
    # Closes INSIDE the window, as live counts them: a name back from a long halt
    # can have plenty of history and almost none of it recent.
    if window.size + 1 < GARCH_MIN_CLOSES or window.size < GARCH_MIN_RETURNS:
        return
    params = fit(window)
    if stats is not None:
        stats["fits"] = stats.get("fits", 0) + 1
        if params is None:
            stats["fallbacks"] = stats.get("fallbacks", 0) + 1
    if params is None:
        for t in range(m0, m1):
            tail = x[max(1, t - FALLBACK_WINDOW + 1):t + 1]
            if tail.size < 2:
                continue
            var = float(np.var(tail, ddof=1))
            path.next_var[t], path.omega[t], path.persistence[t] = var, var, 0.0
        return
    omega, alpha, gamma, beta = (params[k] for k in ("omega", "alpha", "gamma", "beta"))
    eps = x[lo:m1] - params["mu"]
    sigma2 = omega + (alpha + 0.5 * gamma + beta) * params["backcast"]
    for i, e in enumerate(eps):
        sq = float(e) * float(e)
        sigma2 = omega + alpha * sq + gamma * sq * (e < 0) + beta * sigma2
        t = lo + i
        if t >= m0:
            path.next_var[t] = sigma2
            path.omega[t] = omega
            path.persistence[t] = alpha + 0.5 * gamma + beta
            path.fitted[t] = True


def gjr_path(closes: np.ndarray, dates: pd.DatetimeIndex, first_pos: int = 0,
             stats: Optional[Dict[str, int]] = None) -> GjrPath:
    """F2's daily path. At the first bar of each month (from the month holding
    ``first_pos``) the model is refitted on the live window
    (:func:`window_start`); the parameters are then held and the variance updated daily with
    that month's returns. Position ``t`` uses closes up to ``t`` only."""
    c = np.asarray(closes, dtype=float)
    path = _empty_path(c.size)
    x = _simple_returns_pct(c)
    starts = month_start_positions(dates)
    for k, m0 in enumerate(starts):
        m1 = starts[k + 1] if k + 1 < len(starts) else c.size
        if m1 > first_pos:
            _fit_and_filter(path, x, dates, m0, m1, stats, fit_gjr)
    return path


def gjr_origin_path(closes: np.ndarray, dates: pd.DatetimeIndex, positions: Sequence[int],
                    stats: Optional[Dict[str, int]] = None,
                    fit: Optional[Callable[[np.ndarray], Optional[Dict[str, float]]]] = None) -> GjrPath:
    """F1's baseline: the model refitted at every one of ``positions``, as the
    live estimator refits every cycle; NaN elsewhere. A month-old fit loses
    measurably to a fresh one, so holding it would flatter every candidate."""
    c = np.asarray(closes, dtype=float)
    path = _empty_path(c.size)
    x = _simple_returns_pct(c)
    for t in positions:
        _fit_and_filter(path, x, dates, int(t), int(t) + 1, stats, fit or fit_gjr)
    return path


# ---------------------------------------------------------------------------
# F1: HAR, the blend, the test
# ---------------------------------------------------------------------------

def har_forecast(r: np.ndarray, dates: pd.DatetimeIndex, h: int, first_pos: int = 0) -> np.ndarray:
    """Corsi HAR on daily squared returns, refit at each month start on every
    earlier day whose ``h``-day target is complete (expanding window). A
    forecast outside the range of the training targets is replaced by their
    mean (the Bollerslev, Patton and Quaedvlieg 2016 insanity filter)."""
    sq = r ** 2
    feats = np.column_stack([np.ones(r.size), sq, trailing_mean(sq, HAR_WEEK), trailing_mean(sq, HAR_MONTH)])
    target = forward_rv(r, h)
    usable = np.isfinite(feats).all(axis=1) & np.isfinite(target)
    out = np.full(r.size, np.nan)
    starts = month_start_positions(dates)
    for k, m0 in enumerate(starts):
        m1 = starts[k + 1] if k + 1 < len(starts) else r.size
        if m1 <= first_pos:
            continue
        train = np.flatnonzero(usable[: max(0, m0 - h + 1)])  # s + h <= m0
        if train.size < HAR_MIN_TRAIN:
            continue
        beta, *_ = np.linalg.lstsq(feats[train], target[train], rcond=None)
        y = target[train]
        pred = feats[m0:m1] @ beta
        pred = np.where((pred < y.min()) | (pred > y.max()), y.mean(), pred)
        out[m0:m1] = pred
    return out


def blend_forecast(positions: np.ndarray, har: np.ndarray, gjr: np.ndarray, rv: np.ndarray,
                   h: int, lookback: int = BLEND_LOOKBACK) -> np.ndarray:
    """``w*har + (1-w)*gjr`` at each origin, ``w`` proportional to 1 / each one's
    mean QLIKE over the symbol's origins in the previous ``lookback`` sessions
    whose window had ended by the origin. Equal weights until one has."""
    pos = np.asarray(positions, dtype=int)
    loss_h = qlike(rv, har)
    loss_g = qlike(rv, gjr)
    both = np.isfinite(loss_h) & np.isfinite(loss_g)
    out = np.full(pos.size, np.nan)
    for i, t in enumerate(pos):
        seen = both & (pos + h <= t) & (pos >= t - lookback)
        w = 0.5
        if seen.any():
            a, b = float(loss_h[seen].mean()), float(loss_g[seen].mean())
            if a + b > DEGENERATE_STD:
                w = b / (a + b)  # inverse-loss weights: (1/a) / (1/a + 1/b)
        out[i] = w * har[i] + (1.0 - w) * gjr[i]
    return out


def dm_test(delta: Sequence[float]) -> Dict[str, Any]:
    """One-sided Diebold-Mariano test of ``mean(delta) > 0`` on non-overlapping
    origins: Newey-West variance with lag ``floor(4 (n/100)^(2/9))`` and the
    Harvey-Leybourne-Newbold factor for a one-step forecast, t with n-1 df."""
    from scipy import stats as sps

    d = np.asarray(list(delta), dtype=float)
    d = d[np.isfinite(d)]
    n = d.size
    out: Dict[str, Any] = {"n": int(n), "mean": float(d.mean()) if n else None,
                           "stat": None, "p": None, "lag": None, "reason": None}
    if n < 20:
        out["reason"] = f"only {n} origins (< 20)"
        return out
    lag = int(math.floor(4.0 * (n / 100.0) ** (2.0 / 9.0)))
    e = d - d.mean()
    var = float(e @ e) / n
    for k in range(1, lag + 1):
        var += 2.0 * (1.0 - k / (lag + 1.0)) * float(e[k:] @ e[:-k]) / n
    out["lag"] = lag
    if not var > 0 or math.sqrt(var) < DEGENERATE_STD:
        out["reason"] = "degenerate variance"
        return out
    stat = float(d.mean()) / math.sqrt(var / n) * math.sqrt((n - 1.0) / n)
    out["stat"] = stat
    out["p"] = float(sps.t.sf(stat, n - 1))
    return out


def f1_symbol(closes: np.ndarray, dates: pd.DatetimeIndex, origins: Sequence[int], h: int,
              path: GjrPath) -> pd.DataFrame:
    """One symbol's origin table: realized variance, the four forecasts and the
    trailing 22-day variance (for the volatility buckets). ``origins`` are bar
    positions on the replay's origin grid, warm-up origins included."""
    r = log_returns(closes)
    pos = np.array([t for t in origins if MIN_HISTORY <= t < len(closes) - h], dtype=int)
    columns = ["date", "rv", "rv22", *F1_MODELS]
    if pos.size == 0:
        return pd.DataFrame(columns=columns)
    rv = forward_rv(r, h)[pos]
    first = int(pos[0])
    har = har_forecast(r, dates, h, first)[pos]
    gjr = path.horizon_variance(h)[pos]
    ewma = h * ewma_next_var(r)[pos]
    blend = blend_forecast(pos, har, gjr, rv, h)
    rv22 = trailing_mean(r ** 2, HAR_MONTH)[pos]
    frame = pd.DataFrame({"date": dates[pos], "rv": rv, "rv22": rv22, "gjr": gjr, "har": har,
                          "ewma": ewma, "blend": blend})
    ok = np.ones(len(frame), dtype=bool)
    for m in F1_MODELS:
        ok &= np.isfinite(frame[m].to_numpy()) & (frame[m].to_numpy() > 0)
    ok &= np.isfinite(rv) & (rv >= RV_FLOOR)
    return frame.loc[ok, columns].reset_index(drop=True)


def f1_result(rows: pd.DataFrame) -> Dict[str, Any]:
    """Average across symbols within each origin day, then test each candidate
    against the live estimate. Adds MSE and volatility-tercile results
    (exploratory)."""
    if rows.empty:
        return {"reason": "no scored origins", "n_rows": 0, "candidates": {}, "recommend": None}
    rows = rows.reset_index(drop=True)
    loss = {m: qlike(rows["rv"].to_numpy(), rows[m].to_numpy()) for m in F1_MODELS}
    mse = {m: (rows["rv"].to_numpy() - rows[m].to_numpy()) ** 2 for m in F1_MODELS}
    date = rows["date"]
    rank = rows.groupby("date")["rv22"].rank(method="first", pct=True)
    bucket = np.where(rank <= 1 / 3, "low", np.where(rank <= 2 / 3, "middle", "high"))
    out: Dict[str, Any] = {
        "reason": None,
        "n_rows": int(len(rows)),
        "n_origins": int(date.nunique()),
        "mean_qlike": {m: float(np.mean(loss[m])) for m in F1_MODELS},
        "mean_mse": {m: float(np.mean(mse[m])) for m in F1_MODELS},
        "candidates": {},
    }
    for c in F1_CANDIDATES:
        delta = pd.Series(loss[F1_BASELINE] - loss[c])
        daily = delta.groupby(date).mean().sort_index()
        test = dm_test(daily.to_numpy())
        by_bucket = delta.groupby(bucket).mean()
        passes = test["p"] is not None and test["p"] < F1_ALPHA and test["mean"] > 0
        out["candidates"][c] = {**test, "passes": bool(passes),
                                "mean_delta_by_vol_tercile": {str(k): float(v) for k, v in by_bucket.items()}}
    winners = [c for c in F1_CANDIDATES if out["candidates"][c]["passes"]]
    out["recommend"] = max(winners, key=lambda c: out["candidates"][c]["mean"]) if winners else None
    return out


# ---------------------------------------------------------------------------
# F2: dividends
# ---------------------------------------------------------------------------

def dividend_ratios(rows: Sequence[Mapping[str, Any]], dates: pd.DatetimeIndex,
                    raw_close: np.ndarray) -> Tuple[np.ndarray, int]:
    """Per bar, the cash dividend going ex that day as a share of the previous
    as-traded close (0 where none). NaN where a dividend cannot be sized
    (no previous close, or a share of 100% or more): windows that cover it are
    not scored. Returns ``(ratios, rows_skipped_as_unreadable)``. The "dividend"
    field (as paid) is used with the as-traded close, so splits cancel."""
    out = np.zeros(len(dates))
    skipped = 0
    for row in rows or ():
        try:
            ex = pd.Timestamp(str(row["date"])[:10])
            amount = float(row["dividend"])
        except (KeyError, TypeError, ValueError):
            skipped += 1
            continue
        if not math.isfinite(amount) or amount <= 0:
            skipped += 1
            continue
        i = int(dates.searchsorted(ex))
        if i <= 0 or i >= len(dates):
            continue  # before the first bar or after the last: affects no window
        prev = float(raw_close[i - 1])
        if not (math.isfinite(prev) and prev > 0 and amount < prev):
            out[i] = np.nan
            continue
        out[i] += amount / prev
    return out, skipped


def price_log_return(closes: np.ndarray, ratios: np.ndarray, h: int) -> np.ndarray:
    """The PRICE move over ``h`` bars: the total-return log move of the
    dividend-adjusted closes, plus ``ln(1 - D/P)`` for each dividend going ex
    inside ``(t, t+h]``."""
    n = closes.size
    out = np.full(n, np.nan)
    if n <= h:
        return out
    drop = np.log1p(-ratios)
    windows = np.lib.stride_tricks.sliding_window_view(drop[1:], h)
    out[: n - h] = np.log(closes[h:] / closes[:-h]) + windows.sum(axis=1)
    return out


def trailing_yield(ratios: np.ndarray, dates: pd.DatetimeIndex) -> np.ndarray:
    """Sum of dividend shares with an ex-date in the 365 days up to each bar;
    NaN where one of those dividends could not be sized."""
    days = dates.to_numpy().astype("datetime64[D]")
    unknown = np.concatenate([[0], np.cumsum(np.isnan(ratios))])
    cum = np.concatenate([[0.0], np.cumsum(np.nan_to_num(ratios, nan=0.0))])
    start = np.searchsorted(days, days - np.timedelta64(365, "D"), side="right")
    out = cum[1:] - cum[start]
    out[(unknown[1:] - unknown[start]) > 0] = np.nan
    return out


def yield_group(y: float) -> str:
    if y >= HIGH_YIELD:
        return "high_yield"
    return "payer" if y > 0 else "non_payer"


# ---------------------------------------------------------------------------
# F2: the two bands
# ---------------------------------------------------------------------------

def monte_carlo_drift(closes: np.ndarray, dates: pd.DatetimeIndex, yields: np.ndarray,
                      first_pos: int = 0) -> np.ndarray:
    """The band centre's daily log drift relative to the day's price, by today's
    rule: the shrunk mean log return of the live window (:func:`window_start`),
    moved down by the trailing dividend yield. ``h`` times this is the centre of
    an ``h``-day band."""
    from forecasting_engine import ForecastingEngine, clean_log_returns

    n = closes.size
    out = np.full(n, np.nan)
    series = pd.Series(closes)
    for t in range(max(first_pos, MIN_HISTORY), n):
        r = clean_log_returns(series.iloc[window_start(dates, t):t + 1])
        mu = ForecastingEngine.shrink_drift(float(r.mean()), float(r.std()), len(r))
        if not math.isfinite(mu):
            continue
        shift = ForecastingEngine.dividend_daily_log_drift(float(yields[t]))
        out[t] = mu - (shift or 0.0)
    return out


def published_scales(err: np.ndarray, dates: pd.DatetimeIndex, h: int, first_pos: int = 0) -> np.ndarray:
    """The live per-symbol widening factor, replayed: at day ``t``, from this
    symbol's earlier bands that had already fallen due.

    ``err[i] = |x_i - c_i| / s_i`` (the standardized error against the raw
    band). Production's rule and limits (``ForecastTracker.mc_band_calibration``):
    due date strictly before ``t``, the same lookback, at least
    ``MC_BAND_CALIBRATION_MIN_ROWS`` rows and
    ``..._MIN_INDEPENDENT`` non-overlapping outcomes, factor in [1, max]."""
    from forecasting import forecast_tracker as ft

    n = err.size
    out = np.ones(n)
    days = dates.normalize()
    bday_due = days + pd.offsets.BDay(h)
    lookback = pd.Timedelta(days=ft.band_calibration_lookback_days(
        ft.MC_BAND_CALIBRATION_WINDOW_DAYS, h, ft.MC_BAND_CALIBRATION_MIN_ROWS,
        ft.MC_BAND_CALIBRATION_MIN_INDEPENDENT))
    finite = np.isfinite(err)
    for t in range(max(first_pos, 0), n):
        start = int(days.searchsorted(days[t] - lookback))
        stop = max(start, t - h)  # outcome session i+h strictly before t
        idx = np.arange(start, stop)
        idx = idx[finite[start:stop] & (bday_due[start:stop] < days[t])]
        if idx.size < ft.MC_BAND_CALIBRATION_MIN_ROWS:
            continue
        # n >= 3h distinct days always holds three non-overlapping outcomes.
        if idx.size < ft.MC_BAND_CALIBRATION_MIN_INDEPENDENT * h and ft.count_non_overlapping_outcomes(
                days[idx], h) < ft.MC_BAND_CALIBRATION_MIN_INDEPENDENT:
            continue
        q = float(np.quantile(err[idx], NOMINAL))
        out[t] = min(float(ft.MC_BAND_CALIBRATION_MAX_SCALE), max(1.0, q / Z90))
    return out


def aci_half_widths(err: np.ndarray, h: int, first_pos: int = 0) -> Tuple[np.ndarray, np.ndarray]:
    """Gibbs and Candes adaptive conformal inference per symbol and horizon.

    Day ``t`` first applies one update per earlier band whose outcome session
    is strictly before ``t`` (``alpha += gamma * (0.10 - miss)``, clipped), then
    issues its band at ``alpha_t``. A miss is measured against the band ACI
    itself issued. Returns ``(alpha_t, z_t)``; NaN before ``first_pos``."""
    n = err.size
    alphas = np.full(n, np.nan)
    z = np.full(n, np.nan)
    alpha = 1.0 - NOMINAL
    j = max(first_pos, 0)
    for t in range(max(first_pos, 0), n):
        while j + h < t:
            if math.isfinite(err[j]):
                miss = 1.0 if err[j] > z[j] else 0.0
                alpha = min(ACI_BOUNDS[1], max(ACI_BOUNDS[0], alpha + ACI_GAMMA * ((1.0 - NOMINAL) - miss)))
            j += 1
        alphas[t] = alpha
        z[t] = _NORMAL.inv_cdf(1.0 - alpha / 2.0)
    return alphas, z


def f2_symbol(closes: np.ndarray, ratios: np.ndarray, dates: pd.DatetimeIndex, h: int, path: GjrPath,
              origins: Sequence[int], warmup_pos: int = 0,
              drift: Optional[np.ndarray] = None) -> pd.DataFrame:
    """One symbol's scored bands at ``origins`` (bar positions). Daily bands
    from ``warmup_pos`` feed both the widening factor and ACI. Widths, centres
    and errors are in log space relative to the day's price."""
    columns = ["date", "group", "cover_raw", "cover_mc", "cover_aci", "width_raw", "width_mc",
               "width_aci", "winkler_mc", "winkler_aci"]
    pos = np.array([t for t in origins if MIN_HISTORY <= t < len(closes) - h], dtype=int)
    if pos.size == 0:
        return pd.DataFrame(columns=columns)
    start = max(warmup_pos, MIN_HISTORY)
    yields = trailing_yield(ratios, dates)
    if drift is None:
        drift = monte_carlo_drift(closes, dates, yields, start)
    centre = drift * h
    sd = np.sqrt(path.horizon_variance(h))  # sigma_daily * sqrt(h)
    realized = price_log_return(closes, ratios, h)
    miss_by = np.abs(realized - centre)
    with np.errstate(invalid="ignore", divide="ignore"):
        err = np.where(sd > DEGENERATE_STD, miss_by / sd, np.nan)
    scale = published_scales(err, dates, h, start)
    _, z_aci = aci_half_widths(err, h, start)

    pos = pos[np.isfinite(err[pos]) & np.isfinite(z_aci[pos]) & np.isfinite(yields[pos])]
    half = {"raw": Z90 * sd[pos], "mc": Z90 * scale[pos] * sd[pos], "aci": z_aci[pos] * sd[pos]}
    frame = {"date": dates[pos], "group": [yield_group(float(yields[t])) for t in pos]}
    for name, w in half.items():
        frame[f"cover_{name}"] = (miss_by[pos] <= w).astype(int)
        frame[f"width_{name}"] = 2.0 * w
    for name in ("mc", "aci"):
        frame[f"winkler_{name}"] = 2.0 * half[name] + (2.0 / (1.0 - NOMINAL)) * np.maximum(
            0.0, miss_by[pos] - half[name])
    return pd.DataFrame(frame, columns=columns)


def _block_bootstrap_d(n_by: np.ndarray, mc_by: np.ndarray, aci_by: np.ndarray, use: List[int],
                       n_draws: int, seed: int) -> Dict[str, Any]:
    """Moving-block bootstrap over origin dates of D. Arrays are dates x groups:
    band counts and covered counts. ``p`` is the share of draws with no gain
    (``D* <= 0``). Centring the draws on the observed D is not valid here: D is
    a difference of absolute gaps, so near 90% coverage the centred draws cannot
    reach the observed value and p collapses to its minimum."""
    n = n_by.shape[0]
    block = min(BLOCK_ORIGINS, n)
    rng = np.random.default_rng(seed)
    offsets = np.arange(block)
    n_blocks = int(math.ceil(n / block))
    draws: List[np.ndarray] = []
    done = 0
    while done < n_draws:
        m = min(500, n_draws - done)
        starts = rng.integers(0, n - block + 1, size=(m, n_blocks))
        idx = (starts[:, :, None] + offsets[None, None, :]).reshape(m, -1)[:, :n]
        total = n_by[idx][:, :, use].sum(axis=1)
        with np.errstate(invalid="ignore", divide="ignore"):
            gap_mc = np.abs(mc_by[idx][:, :, use].sum(axis=1) / total - NOMINAL)
            gap_aci = np.abs(aci_by[idx][:, :, use].sum(axis=1) / total - NOMINAL)
        draws.append(np.nanmean(gap_mc - gap_aci, axis=1))
        done += m
    d = np.concatenate(draws)
    d = d[np.isfinite(d)]
    p = (1.0 + float(np.sum(d <= 0.0))) / (1.0 + d.size)
    lo, hi = (float(v) for v in np.percentile(d, [5.0, 95.0]))
    return {"p": p, "n_draws": int(d.size), "block_origins": block, "seed": seed, "ci90": [lo, hi]}


def f2_result(rows: pd.DataFrame, *, n_draws: int = N_DRAWS, seed: int = SEED) -> Dict[str, Any]:
    """Coverage gaps by dividend group, D = mean over groups of (gap_mc -
    gap_aci), its one-sided bootstrap p and the width guard."""
    if rows.empty:
        return {"reason": "no scored bands", "n_rows": 0, "groups": {}, "recommend": False}
    groups: Dict[str, Any] = {}
    for g in GROUPS:
        sub = rows[rows["group"] == g]
        n = int(len(sub))
        if n == 0:
            groups[g] = {"n": 0, "underpowered": True}
            continue
        cov = {k: float(sub[f"cover_{k}"].mean()) for k in ("raw", "mc", "aci")}
        width = {k: float(sub[f"width_{k}"].median()) for k in ("raw", "mc", "aci")}
        ratio = width["aci"] / width["mc"] if width["mc"] > 0 else None
        groups[g] = {
            "n": n, "underpowered": n < MIN_GROUP_BANDS,
            "coverage": cov, "gap_mc": abs(cov["mc"] - NOMINAL), "gap_aci": abs(cov["aci"] - NOMINAL),
            "median_width": width, "width_ratio_aci_to_mc": ratio,
            "width_ok": ratio is not None and ratio <= WIDTH_GUARD,
            "winkler_mc": float(sub["winkler_mc"].mean()), "winkler_aci": float(sub["winkler_aci"].mean()),
        }
    powered = [g for g in GROUPS if not groups[g]["underpowered"]]
    by_year = rows.groupby(rows["date"].dt.year)[["cover_raw", "cover_mc", "cover_aci"]].mean()
    out: Dict[str, Any] = {
        "reason": None, "n_rows": int(len(rows)), "n_dates": int(rows["date"].nunique()), "groups": groups,
        "coverage_by_year": {str(y): {k: float(v) for k, v in r.items()} for y, r in by_year.iterrows()},
        "D": None, "bootstrap": None, "width_guard": None, "recommend": False,
    }
    if not powered:
        out["reason"] = f"no group has {MIN_GROUP_BANDS} scored bands"
        return out
    observed = float(np.mean([groups[g]["gap_mc"] - groups[g]["gap_aci"] for g in powered]))
    keys = [rows["date"], pd.Categorical(rows["group"], categories=list(GROUPS))]
    agg = rows.groupby(keys, observed=False)[["cover_mc", "cover_aci"]].agg(["size", "sum"])

    def table(column: str, stat: str) -> np.ndarray:
        return agg[(column, stat)].unstack().reindex(columns=list(GROUPS)).fillna(0).to_numpy(dtype=float)

    boot = _block_bootstrap_d(table("cover_mc", "size"), table("cover_mc", "sum"), table("cover_aci", "sum"),
                              [GROUPS.index(g) for g in powered], n_draws, seed)
    guard = all(groups[g]["width_ok"] for g in GROUPS if groups[g]["n"])
    out.update({"D": observed, "bootstrap": boot, "width_guard": guard,
                "recommend": bool(observed > 0 and boot["p"] < F2_ALPHA and guard)})
    return out
