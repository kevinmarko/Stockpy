"""
validation/lab_point_skill.py
=============================
Pure rules for study **F4** (``docs/experiments/f4_point_skill.md``): over all
names together, does any live point forecaster beat the naive "price stays
flat" forecast at 30 trading days?

Every choice here is the one fixed in that file before any price data was read.
No database, no network, no settings. A forecast made for day ``t`` uses bars up
to ``t`` only; ``tests/test_lab_point_skill.py`` pins that with a perturbation
test. The model code is the live engine's own (``forecasting_engine.py``).

Vocabulary: a *deviation* is ``ln(forecast / price at the origin)``. Naive's
deviation is 0. All losses are ``|deviation - realized price move|`` divided by
the name's own ``sigma * sqrt(h)`` (its *scale*).
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from forecasting.overlap_robust_test import VOL_CLUSTER_DAYS, har_t_test

# ---- registered constants -------------------------------------------------
HORIZON = 30
HORIZONS = (10, 30, 60, 90)
STEP = 10                       # sessions between origins
WINDOW_CALENDAR_DAYS = 504      # the live read window (settings.BARS_BACKFILL_DAYS)
MIN_WINDOW_BARS = 252
CLAMP_K = 4.0                   # settings.FORECAST_CLAMP_SIGMA_K at registration
INPUT_TOLERANCE = 0.05
ARIMA, HOLT_WINTERS, MONTE_CARLO, PROPHET = "arima", "holt_winters", "monte_carlo_median", "prophet"
BASE_MODELS = (ARIMA, HOLT_WINTERS, MONTE_CARLO, PROPHET)
BLEND = "equal_blend"
MODELS = BASE_MODELS + (BLEND,)
DRIFT = "constant_drift"        # the control forecast, never a candidate
ALPHA = 0.05
MIN_GAIN = 0.005                # smallest relative error reduction worth acting on
MIN_NAMES_PER_DATE = 20
SPLIT_YEAR = 2021               # halves: before / from this year
OPINION_BAND = 0.01             # the signal ignores forecasts within 1% of price

# size check
SIZE_DRAWS = 2000
SIZE_SEED = 20270104
NOISES = ("simulated", "real_moves")
LONG_RUN_DAYS = 120             # a harder noise, reported only: regimes twice as long as the test assumes
SIZE_BAR_05 = 0.075
SIZE_BAR_01 = 0.02
POWER_TARGET = 0.80
MARKET_SHARE = 0.30             # share of a simulated name's variance from the market
GAIN_TARGETS = (0.001, 0.0025, MIN_GAIN, 0.01, 0.02, 0.04)
CALIBRATION_DRAWS = 40

_DEGENERATE = 1e-12
REASON_OK = ""
REASON_NO_OUTPUT = "no_output"


# ---------------------------------------------------------------------------
# Forecasts at one origin
# ---------------------------------------------------------------------------

def window_slice(dates: pd.DatetimeIndex, pos: int) -> slice:
    """The bars the live engine would read at ``dates[pos]``: the last
    :data:`WINDOW_CALENDAR_DAYS` calendar days, that day included."""
    first = dates[pos] - pd.Timedelta(days=WINDOW_CALENDAR_DAYS)
    return slice(int(dates.searchsorted(first, side="left")), pos + 1)


def forecast_origin(closes: np.ndarray, dates: pd.DatetimeIndex, pos: int, engine: Any,
                    last_price: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """One name's forecasts at one origin, from bars up to ``pos`` only.

    ``closes`` are dividend-adjusted. The window is rescaled so its last close
    is ``last_price`` (the as-traded close), because an adjusted level depends
    on dividends paid after the origin. ``None`` leaves the level alone; a
    ``last_price`` that is not a price gives no forecast.

    Returns ``{"sigma", "<model>_<h>", "<model>_<h>_reason"}`` with deviations;
    a model that gave nothing, or that a live guard dropped, is NaN with its
    reason. ``None`` when the window is too short or its volatility cannot be
    measured."""
    from forecasting_engine import (GUARD_REASON_CLAMP, apply_forecast_guards, clean_log_returns,
                                    realized_daily_log_sigma)

    window = window_slice(dates, pos)
    c = np.array(closes[window], dtype=float)
    if c.size < MIN_WINDOW_BARS or not (np.isfinite(c).all() and (c > 0).all()):
        return None
    if last_price is not None:
        if not (math.isfinite(last_price) and last_price > 0):
            return None  # the adjusted level alone would depend on later dividends
        c = c * (float(last_price) / c[-1])
    # Prophet's optimizer turns a difference in the last binary digit into a
    # different forecast (up to 0.9% in a test), and a later dividend changes that
    # digit. Rounding makes the forecast repeatable.
    c = np.round(c, 8)
    sigma = realized_daily_log_sigma(c)
    if sigma is None:
        return None
    price = float(c[-1])
    returns = clean_log_returns(c)
    mu = engine.shrink_drift(float(returns.mean()), float(returns.std()), len(returns))
    arima = engine.run_arima_fit(c)
    hw = engine.run_holt_winters_fit(c)
    prophet = engine.run_prophet_forecast(pd.Series(c, index=dates[window]), HORIZON, ticker=None,
                                          persist=False)[0]
    out: Dict[str, Any] = {"sigma": float(sigma)}
    for h in HORIZONS:
        raw = {
            ARIMA: engine.forecast_from_arima_fit(arima, h),
            HOLT_WINTERS: engine.forecast_from_hw_fit(hw, h, c),
            # The live Monte Carlo point is the exact GBM median.
            MONTE_CARLO: price * math.exp(mu * h) if math.isfinite(mu) else float("nan"),
        }
        if h == HORIZON:
            raw[PROPHET] = prophet
        usable = {k: float(v) for k, v in raw.items() if v is not None and math.isfinite(v) and v > 0}
        kept, dropped = apply_forecast_guards(usable, {k: price for k in usable}, price, sigma, h,
                                              CLAMP_K, INPUT_TOLERANCE)
        why = {name: reason for name, reason, _ in dropped}
        for name in raw:
            out[f"{name}_{h}"] = math.log(kept[name] / price) if name in kept else float("nan")
            out[f"{name}_{h}_reason"] = REASON_OK if name in kept else (
                why.get(name) or REASON_NO_OUTPUT)
        # Equal weights on prices, over the models that survived (as the live
        # blend renormalizes); it is missing only when none did.
        out[f"{BLEND}_{h}"] = math.log(float(np.mean(list(kept.values()))) / price) if kept else float("nan")
        out[f"{BLEND}_{h}_reason"] = REASON_OK if kept else (
            GUARD_REASON_CLAMP if dropped else REASON_NO_OUTPUT)
    return out


def models_at(h: int) -> Tuple[str, ...]:
    return MODELS if h == HORIZON else tuple(m for m in MODELS if m != PROPHET)


def census(rows: pd.DataFrame, h: int = HORIZON) -> Dict[str, Any]:
    """How far the forecasts sit from the price. No outcome is involved."""
    out: Dict[str, Any] = {}
    for m in models_at(h):
        dev = rows[f"{m}_{h}"].to_numpy(dtype=float)
        ok = np.isfinite(dev)
        n = int(ok.sum())
        move = np.expm1(dev[ok])
        reasons = rows[f"{m}_{h}_reason"].fillna(REASON_OK).astype(str)
        out[m] = {
            "n": int(dev.size), "missing": int(dev.size - n),
            "missing_by_reason": {k: int(v) for k, v in reasons[~ok].value_counts().items()},
            "share_beyond_1pct": float(np.mean(np.abs(move) > OPINION_BAND)) if n else None,
            "share_flat": float(np.mean(np.abs(move) < 1e-6)) if n else None,
            "mean_move": float(move.mean()) if n else None,
        }
    return out


# ---------------------------------------------------------------------------
# Losses
# ---------------------------------------------------------------------------

def trailing_price_drift(closes: np.ndarray, ratios: np.ndarray, dates: pd.DatetimeIndex, pos: int) -> float:
    """Mean daily log PRICE return of the window ending at ``pos`` (NaN when a
    dividend in it could not be sized)."""
    w = window_slice(dates, pos)
    c = np.asarray(closes[w], dtype=float)
    if c.size < 2:
        return float("nan")
    total = math.log(c[-1] / c[0]) + float(np.log1p(-np.asarray(ratios[w], dtype=float)[1:]).sum())
    return total / (c.size - 1)


def market_drift(rows: pd.DataFrame) -> pd.Series:
    """The constant-drift control's daily rate at each origin date: the mean
    over names of their trailing price drift, averaged over every origin date up
    to and including this one. Known at the origin: every name with a bar that day
    counts, whether or not it still trades when the outcome is due."""
    return rows.groupby("date")["drift"].mean().sort_index().expanding().mean()


def loss_table(rows: pd.DataFrame, h: int = HORIZON, outcome: str = "price") -> pd.DataFrame:
    """Per name and origin: the scaled loss of naive (``naive``), of each model,
    of the constant-drift control and of each model after its average deviation
    that day is removed (``<model>_demeaned``).

    ``rows`` needs ``date``, ``sigma``, ``drift``, the deviations and
    ``<outcome>_<h>``. A row without an outcome is not scored. A model with no
    forecast is scored as naive (deviation 0)."""
    col = f"{outcome}_{h}"
    used = [f"{m}_{h}" for m in models_at(h)]
    # Each model's average move of the day, over every forecast it made, also for
    # names that are not scored later.
    leans = rows.groupby("date")[used].mean()
    d = rows[np.isfinite(rows[col].to_numpy(dtype=float)) & (rows["sigma"].to_numpy(dtype=float) > _DEGENERATE)]
    counts = d.groupby("date")["sigma"].transform("size")
    d = d[counts >= MIN_NAMES_PER_DATE]
    out = pd.DataFrame({"date": d["date"].to_numpy()})
    if d.empty:
        return out
    scale = d["sigma"].to_numpy(dtype=float) * math.sqrt(h)
    real = d[col].to_numpy(dtype=float)
    out["naive"] = np.abs(real) / scale
    rate = market_drift(rows).reindex(d["date"]).to_numpy(dtype=float)
    out[DRIFT] = np.abs(rate * h - real) / scale
    for m in models_at(h):
        dev = d[f"{m}_{h}"].to_numpy(dtype=float)
        lean = leans[f"{m}_{h}"].reindex(d["date"]).to_numpy(dtype=float)
        # No forecast is naive in both columns: nothing was said, so there is no lean to remove.
        out[m] = np.abs(np.nan_to_num(dev, nan=0.0) - real) / scale
        out[f"{m}_demeaned"] = np.abs(np.nan_to_num(dev - lean, nan=0.0) - real) / scale
    return out


# ---------------------------------------------------------------------------
# Tests on one value per origin date
# ---------------------------------------------------------------------------

def dependence_steps(h: int) -> int:
    """Origins treated as dependent: ``max(h, 60)`` sessions."""
    return int(math.ceil(max(h, VOL_CLUSTER_DAYS) / STEP))


def tail_p(series: np.ndarray, h: int, side: str) -> Optional[float]:
    """One-sided p-value that the mean is below (``side="lower"``) or above
    (``"upper"``) zero; ``None`` when it cannot be tested."""
    from scipy.special import stdtr

    res = har_t_test(series, dependence_steps(h))
    t, dof = float(res["t"]), res["dof"]
    if dof is None or not math.isfinite(t):
        return None
    return float(stdtr(int(dof), t if side == "lower" else -t))


def same_as_naive(diff: np.ndarray) -> bool:
    return bool(diff.size) and float(np.max(np.abs(diff))) < _DEGENERATE


def gain_upper_bound(diff: np.ndarray, naive: np.ndarray, h: int, alpha: float) -> Optional[float]:
    """The largest relative gain ``s`` not rejected at one-sided ``alpha``.

    A gain of ``s`` or more means ``mean(diff + s * naive) <= 0``, so each ``s``
    is an ordinary test on one series (no ratio, no delta method). A model that
    always equals naive gains exactly 0."""
    if same_as_naive(diff):
        return 0.0
    if tail_p(diff, h, "upper") is None:
        return None

    def rejected(s: float) -> bool:
        p = tail_p(diff + s * naive, h, "upper")
        return p is not None and p <= alpha

    lo, hi = -1.0, 1.0
    if rejected(lo):
        return lo
    if not rejected(hi):
        return hi
    for _ in range(40):
        mid = 0.5 * (lo + hi)
        lo, hi = (lo, mid) if rejected(mid) else (mid, hi)
    return hi


def holm(p_values: Mapping[str, Optional[float]]) -> Dict[str, float]:
    """Holm-adjusted p-values. An untestable model still counts in the family
    and gets 1.0."""
    order = sorted(p_values, key=lambda k: (1.0 if p_values[k] is None else float(p_values[k]), k))
    m, running, out = len(order), 0.0, {}
    for i, name in enumerate(order):
        p = p_values[name]
        running = max(running, min(1.0, (m - i) * (1.0 if p is None else float(p))))
        out[name] = running
    return out


def _by_date(losses: pd.DataFrame) -> pd.DataFrame:
    return losses.groupby("date").mean().sort_index()


def _gain(diff: np.ndarray, naive: np.ndarray) -> Optional[float]:
    base = float(np.mean(naive)) if naive.size else 0.0
    return -float(np.mean(diff)) / base if base > _DEGENERATE else None


def horizon_result(rows: pd.DataFrame, h: int = HORIZON, outcome: str = "price") -> Dict[str, Any]:
    """Every model's numbers at one horizon (no verdict)."""
    losses = loss_table(rows, h, outcome)
    if losses.empty or "naive" not in losses:
        return {"n_rows": 0, "n_dates": 0, "models": {}, "reason": "nothing to score"}
    table = _by_date(losses)
    naive = table["naive"].to_numpy()
    early = np.asarray(table.index.year < SPLIT_YEAR)
    models: Dict[str, Any] = {}
    for m in models_at(h):
        diff = (table[m] - table["naive"]).to_numpy()
        models[m] = {
            "gain": _gain(diff, naive),
            "p": tail_p(diff, h, "lower"),
            "gain_upper_99": gain_upper_bound(diff, naive, h, ALPHA / len(MODELS)),
            "p_vs_constant_drift": tail_p((table[m] - table[DRIFT]).to_numpy(), h, "lower"),
            "p_demeaned": tail_p((table[f"{m}_demeaned"] - table["naive"]).to_numpy(), h, "lower"),
            "gain_first_half": _gain(diff[early], naive[early]),
            "gain_second_half": _gain(diff[~early], naive[~early]),
        }
    drift = (table[DRIFT] - table["naive"]).to_numpy()
    return {"n_rows": int(len(losses)), "n_dates": int(len(table)), "naive_loss": float(naive.mean()),
            "models": models, "constant_drift_gain": _gain(drift, naive), "reason": None}


def _at_most(p: Optional[float], limit: float) -> bool:
    return p is not None and math.isfinite(p) and p <= limit


def verdict(primary: Mapping[str, Any], cannot_tell: Sequence[str] = ()) -> Dict[str, Any]:
    """The registered decision rule on the 30-day price result.

    ``pass``: at least one model clears every bar. ``bounded_no``: every
    model's 99% upper bound is under :data:`MIN_GAIN`. Anything else is
    ``inconclusive``. ``cannot_tell`` names the models whose size check said the
    study cannot detect a gain of :data:`MIN_GAIN`; it is only said of a model that
    neither passed nor was bounded, because a bound is an answer."""
    models = primary.get("models") or {}
    if set(models) != set(MODELS):
        return {"verdict": "inconclusive", "passed": [], "models": {}, "reason": "not every model was scored"}
    adjusted = holm({m: models[m]["p"] for m in MODELS})
    detail: Dict[str, Any] = {}
    for m in MODELS:
        r = models[m]
        halves = (r["gain_first_half"], r["gain_second_half"])
        checks = {
            "significant": adjusted[m] <= ALPHA,
            "gain_large_enough": r["gain"] is not None and r["gain"] >= MIN_GAIN,
            "beats_constant_drift": _at_most(r["p_vs_constant_drift"], ALPHA),
            "beats_naive_without_its_lean": _at_most(r["p_demeaned"], ALPHA),
            "both_halves_positive": all(g is not None and g > 0 for g in halves),
        }
        upper = r["gain_upper_99"]
        bounded_model = upper is not None and upper < MIN_GAIN
        detail[m] = {"holm_p": adjusted[m], "checks": checks, "passed": all(checks.values()),
                     "bounded_below_min_gain": bounded_model,
                     "cannot_tell": m in cannot_tell and not bounded_model and not all(checks.values())}
    passed = [m for m in MODELS if detail[m]["passed"]]
    bounded = all(detail[m]["bounded_below_min_gain"] for m in MODELS)
    name = "pass" if passed else "bounded_no" if bounded else "inconclusive"
    return {"verdict": name, "passed": passed, "models": detail, "reason": None}


# ---------------------------------------------------------------------------
# Side results (exploratory)
# ---------------------------------------------------------------------------

def rank_result(rows: pd.DataFrame, h: int = HORIZON) -> Dict[str, Any]:
    """Does a model rank names correctly within a day? The mean over dates of
    the Spearman correlation of scaled deviation and scaled price move. A date on
    which the model said the same thing about every name has no ranking and is
    left out (counted)."""
    col = f"price_{h}"
    d = rows[np.isfinite(rows[col].to_numpy(dtype=float))]
    out: Dict[str, Any] = {}
    for m in models_at(h):
        values: List[float] = []
        undefined = 0
        for _, g in d.groupby("date"):
            if len(g) < MIN_NAMES_PER_DATE:
                continue
            dev = g[f"{m}_{h}"].fillna(0.0) / g["sigma"]
            real = g[col] / g["sigma"]
            said = g[f"{m}_{h}"].fillna(0.0).to_numpy(dtype=float)
            if float(np.ptp(said)) < _DEGENERATE or float(real.std()) < _DEGENERATE:
                undefined += 1
                continue
            values.append(float(dev.rank().corr(real.rank())))
        arr = np.asarray(values)
        out[m] = {"n_dates": int(arr.size), "dates_without_a_ranking": undefined,
                  "mean_ic": float(arr.mean()) if arr.size else None,
                  "p": tail_p(arr, h, "upper") if arr.size else None}
    return out


def group_gains(rows: pd.DataFrame, h: int = HORIZON) -> Dict[str, Any]:
    """Each model's gain inside each dividend group (F2's groups). Shares only:
    no test is made here."""
    out: Dict[str, Any] = {}
    for group, sub in rows.dropna(subset=["group"]).groupby("group"):
        losses = loss_table(sub, h)
        if "naive" not in losses:
            out[str(group)] = {"n_rows": 0, "gains": {}}
            continue
        table = _by_date(losses)
        naive = table["naive"].to_numpy()
        out[str(group)] = {"n_rows": int(len(losses)), "n_dates": int(len(table)),
                           "gains": {m: _gain((table[m] - table["naive"]).to_numpy(), naive) for m in models_at(h)}}
    return out


# ---------------------------------------------------------------------------
# Size check: is the test honest, and what can it see?
# ---------------------------------------------------------------------------

class Panel:
    """The saved 30-day deviations as a dates x names array in units of
    ``sigma * sqrt(h)``. ``dev[m]`` is NaN where a name has no forecast row that
    day, and 0 where the row has none from that model."""

    def __init__(self, rows: pd.DataFrame, grid: pd.DatetimeIndex):
        h = HORIZON
        scale = rows["sigma"].to_numpy(dtype=float) * math.sqrt(h)
        names = self.names = sorted(rows["symbol"].unique())
        i = grid.get_indexer(pd.DatetimeIndex(rows["date"]))
        j = pd.Index(names).get_indexer(rows["symbol"])
        shape = (len(grid), len(names))
        self.scale = np.full(shape, np.nan)
        self.scale[i, j] = scale
        self.dev: Dict[str, np.ndarray] = {}
        for m in MODELS:
            a = np.full(shape, np.nan)
            a[i, j] = np.nan_to_num(rows[f"{m}_{h}"].to_numpy(dtype=float), nan=0.0) / scale
            self.dev[m] = a


def _window_sums(blocks: np.ndarray) -> np.ndarray:
    """``out[t] = blocks[t] + blocks[t+1] + blocks[t+2]`` (one 30-day outcome
    from three 10-day ones); the last rows, whose window is incomplete, drop."""
    k = HORIZON // STEP
    out = blocks[: blocks.shape[0] - k + 1].copy()
    for s in range(1, k):
        out += blocks[s: blocks.shape[0] - k + 1 + s]
    return out


def simulated_outcomes(rng: np.random.Generator, n_dates: int, n_names: int) -> np.ndarray:
    """Made-up 30-day outcomes in volatility units: one market factor with
    GARCH(1,1), Student-t(5) daily returns, plus each name's own Student-t(5)
    move, both scaled by the same slowly moving market volatility, so losses
    cluster in time and across names. Symmetric around zero."""
    k = HORIZON // STEP
    days = (n_dates + k - 1) * STEP
    burn = 250
    z = rng.standard_t(5, days + burn) / math.sqrt(5.0 / 3.0)
    a, b = 0.08, 0.90
    market, var = np.empty(days + burn), 1.0
    vol = np.empty(days + burn)
    for i in range(days + burn):
        vol[i] = math.sqrt(var)
        market[i] = vol[i] * z[i]
        var = (1.0 - a - b) + a * market[i] ** 2 + b * var
    market_blocks = market[burn:].reshape(-1, STEP).sum(axis=1)
    vol_blocks = np.sqrt((vol[burn:].reshape(-1, STEP) ** 2).sum(axis=1))
    own = rng.standard_t(5, (market_blocks.size, n_names)) / math.sqrt(5.0 / 3.0) * vol_blocks[:, None]
    blocks = math.sqrt(MARKET_SHARE) * market_blocks[:, None] + math.sqrt(1.0 - MARKET_SHARE) * own
    return _window_sums(blocks) / math.sqrt(HORIZON)


def flipped_outcomes(rng: np.random.Generator, blocks: np.ndarray, run_days: int = VOL_CLUSTER_DAYS) -> np.ndarray:
    """Real 10-day price moves (dates x names) with the sign of the whole market
    flipped at random for every stretch of ``run_days`` sessions. Real sizes, clustering
    and co-movement; the direction, which is all a forecast is scored on, is
    made up."""
    run = run_days // STEP
    offset = int(rng.integers(0, run))
    group = (np.arange(blocks.shape[0]) + offset) // run
    signs = rng.choice((-1.0, 1.0), size=int(group.max()) + 1)
    return _window_sums(blocks * signs[group][:, None])


def _date_means(x: np.ndarray, use: np.ndarray) -> np.ndarray:
    n = use.sum(axis=1)
    keep = n >= MIN_NAMES_PER_DATE
    return np.where(use, x, 0.0).sum(axis=1)[keep] / n[keep]


def boundary_draw(noise: np.ndarray, dev: np.ndarray, k: float) -> Tuple[np.ndarray, np.ndarray]:
    """Per-date ``(model loss - naive loss, naive loss)`` when the outcome is
    ``noise + k * deviation``. At ``k = 1/2`` the model's error is ``noise -
    dev/2`` and naive's is ``noise + dev/2``; the noise is symmetric, so both
    have the same expected size: exactly no skill, on the model's own forecasts.
    ``k > 1/2`` is real skill."""
    real = noise + k * dev
    use = np.isfinite(real)
    naive = _date_means(np.abs(real), use)
    return _date_means(np.abs(dev - real), use) - naive, naive


def strength_for_gain(noises: Sequence[np.ndarray], dev: np.ndarray,
                      targets: Sequence[float]) -> Tuple[Dict[float, Optional[float]], float]:
    """The skill strength ``k`` whose average gain is each target, from a few
    calibration draws. The gain rises from 0 at ``k = 1/2`` to a peak that depends
    on how far the model strays from the price; a target above the peak is
    ``None``: this model could not gain that much whatever happened. Also returns
    the peak."""
    if not np.any(np.abs(np.nan_to_num(dev, nan=0.0)) > _DEGENERATE):
        return {t: None for t in targets}, 0.0
    ks = 0.5 + np.concatenate([[0.0], np.geomspace(0.02, 400.0, 60)])
    gains = np.zeros(ks.size)
    for i, k in enumerate(ks):
        pairs = [boundary_draw(noise, dev, float(k)) for noise in noises]
        gains[i] = _gain(np.concatenate([d for d, _ in pairs]), np.concatenate([n for _, n in pairs])) or 0.0
    peak = int(np.argmax(gains))
    rising, at = np.maximum.accumulate(gains[: peak + 1]), ks[: peak + 1]
    return {t: float(np.interp(t, rising, at)) if rising[-1] >= t else None for t in targets}, float(rising[-1])


def size_check(panel: Panel, real_blocks: np.ndarray, draws: int = SIZE_DRAWS,
               seed: int = SIZE_SEED) -> Dict[str, Any]:
    """How often a no-skill model clears the test, how often a model with a gain
    of :data:`MIN_GAIN` is wrongly called bounded, and the smallest gain the test
    finds 80% of the time. Returns shares only: every outcome is made up.

    ``real_blocks``: real 10-day log price moves, dates x names, on the panel's
    grid (NaN where unknown)."""
    if real_blocks.shape != panel.scale.shape:
        raise ValueError("real_blocks and the panel are on different grids")
    strict = ALPHA / len(MODELS)
    n_dates = panel.scale.shape[0] - HORIZON // STEP + 1
    scale = panel.scale[:n_dates]
    dev = {m: panel.dev[m][:n_dates] for m in MODELS}
    whole = np.isfinite(_window_sums(real_blocks))  # the names and days the read can score

    def noises(stream: int, i: int) -> Dict[str, np.ndarray]:
        rng = np.random.default_rng([seed, stream, i])
        return {"simulated": np.where(whole, simulated_outcomes(rng, n_dates, scale.shape[1]), np.nan),
                "real_moves": flipped_outcomes(rng, real_blocks) / scale,
                "long_runs": flipped_outcomes(rng, real_blocks, LONG_RUN_DAYS) / scale}

    # Every draw is used together with its mirror image. The noise is symmetric,
    # so at k = 1/2 the average gain is then 0 by construction, not by luck.
    calibration = [noises(1, i) for i in range(CALIBRATION_DRAWS // 2)]
    fitted = {src: {m: strength_for_gain([s * c[src] for c in calibration for s in (1.0, -1.0)], dev[m],
                                         GAIN_TARGETS if src == "simulated" else (MIN_GAIN,))
                    for m in MODELS} for src in NOISES}
    strengths = {src: {m: fitted[src][m][0] for m in MODELS} for src in NOISES}
    del calibration

    size = {src: {m: np.zeros(3) for m in MODELS} for src in NOISES}
    skilled = {src: {m: {t: np.zeros(3) for t, k in strengths[src][m].items() if k is not None}
                     for m in MODELS} for src in NOISES}
    untestable = {m: 0 for m in MODELS}
    long_runs = {m: np.zeros(2) for m in MODELS}
    for i in range(draws):
        made_up = noises(0, i)
        longer = made_up.pop("long_runs")
        for m in MODELS:
            p = tail_p(boundary_draw(longer, dev[m], 0.5)[0], HORIZON, "lower")
            long_runs[m] += (_at_most(p, ALPHA), _at_most(p, strict))
        for src, noise in made_up.items():
            for m in MODELS:
                diff, naive = boundary_draw(noise, dev[m], 0.5)
                p = tail_p(diff, HORIZON, "lower")
                if p is None:
                    if same_as_naive(diff):  # it can never pass
                        size[src][m] += (0, 0, 1)
                    else:
                        untestable[m] += 1
                    continue
                size[src][m] += (p <= ALPHA, p <= strict, _bounded(diff, naive, strict))
                for target, tally in skilled[src][m].items():
                    diff, naive = boundary_draw(noise, dev[m], strengths[src][m][target])
                    p = tail_p(diff, HORIZON, "lower")
                    tally += (_at_most(p, strict), _bounded(diff, naive, strict), _gain(diff, naive) or 0.0)

    out: Dict[str, Any] = {"draws": draws, "seed": seed, "bar_at_5pct": SIZE_BAR_05, "bar_at_1pct": SIZE_BAR_01,
                           "models": {}, "untestable_draws": untestable}
    ok = not any(untestable.values())
    for m in MODELS:
        no_skill = {src: {"passes_at_5pct": float(c[m][0] / draws), "passes_at_1pct": float(c[m][1] / draws),
                          "called_bounded": float(c[m][2] / draws)} for src, c in size.items()}
        # What happened when the true gain was MIN_GAIN. None: with its forecasts this
        # close to the price, the model cannot gain that much, so nothing can be wrongly bounded.
        at_min_gain = {src: {"peak_gain": fitted[src][m][1], "strength": strengths[src][m][MIN_GAIN],
                             **dict(zip(("power", "called_bounded", "gain"),
                                        [float(v / draws) for v in skilled[src][m][MIN_GAIN]]
                                        if MIN_GAIN in skilled[src][m] else (None, None, None)))} for src in NOISES}
        wrongly_bounded = {src: at_min_gain[src]["called_bounded"] for src in NOISES}
        within = (all(s["passes_at_5pct"] <= SIZE_BAR_05 and s["passes_at_1pct"] <= SIZE_BAR_01
                      for s in no_skill.values())
                  and all(w is None or w <= SIZE_BAR_01 for w in wrongly_bounded.values()))
        ok = ok and within
        curve = [(float(t[2] / draws), float(t[0] / draws)) for t in skilled["simulated"][m].values()]
        smallest = detectable_gain(curve)
        out["models"][m] = {"no_skill": no_skill, "wrongly_bounded": wrongly_bounded, "within_bar": within,
                            "at_min_gain": at_min_gain,
                            "long_runs_not_a_bar": {"passes_at_5pct": float(long_runs[m][0] / draws),
                                                    "passes_at_1pct": float(long_runs[m][1] / draws)},
                            "power_curve": [{"gain": g, "power": p} for g, p in curve],
                            "detectable_gain": smallest,
                            "cannot_tell": smallest is None or smallest > MIN_GAIN}
    out["passed"] = bool(ok)
    return out


def _bounded(diff: np.ndarray, naive: np.ndarray, alpha: float) -> bool:
    """Is a gain of :data:`MIN_GAIN` rejected (the bounded-no test)?"""
    return _at_most(tail_p(diff + MIN_GAIN * naive, HORIZON, "upper"), alpha)


def detectable_gain(curve: Sequence[Tuple[float, float]]) -> Optional[float]:
    """The gain at which the power curve first reaches 80%, linearly
    interpolated; ``None`` when it never does."""
    prev: Tuple[float, float] = (0.0, 0.0)
    for gain, power in curve:
        if power >= POWER_TARGET:
            return prev[0] + (gain - prev[0]) * (POWER_TARGET - prev[1]) / (power - prev[1])
        prev = (gain, power)
    return None
