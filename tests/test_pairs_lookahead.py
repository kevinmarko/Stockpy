"""No-lookahead perturbation tests for signals.pairs_trading.generate_pairs_signals.

The pairs signal was previously subtly non-causal: `compute_half_life` ran over
the ENTIRE spread series and the resulting half-life set the rolling z-score
window length applied across all of history, so the window at an early bar `t`
depended on data dated after `t`. The fix estimates the half-life from a causal
in-sample warmup prefix (`half_life_lookback` bars) instead.

These tests prove the whole pipeline (Kalman forward-filter hedge → spread →
half-life-derived window → rolling z-score → position state machine) is causal:
perturbing prices strictly AFTER a cutoff must not change any z-score or position
at or before that cutoff.

Per the repo convention (CONSTRAINT #7 — validation uses the same data library as
the other validation tests), the primary test pulls a real cointegrated-ish ETF
pair from Yahoo (yfinance); it skips cleanly when the network/library is
unavailable. A deterministic synthetic variant provides an always-on offline
guarantee.
"""
import numpy as np
import pandas as pd
import pytest

from signals import pairs_trading
from signals.pairs_trading import generate_pairs_signals


def _two_futures(y: pd.Series, x: pd.Series, cutoff: int) -> dict:
    """Two different versions of what happens after ``cutoff``.

    An extreme future alone is not enough: the half-life that sets the z-score
    window can come out the same for it, which hid a full-history half-life. A
    drifting future of ordinary size moves the half-life.
    """
    extreme_y, extreme_x = y.copy(), x.copy()
    extreme_y.iloc[cutoff + 1:] = extreme_y.iloc[cutoff + 1:] * 5.0 + 1000.0
    extreme_x.iloc[cutoff + 1:] = extreme_x.iloc[cutoff + 1:] * 0.2 - 500.0
    step = 3.0 * float(y.iloc[: cutoff + 1].diff().std())
    drifting_y = y.copy()
    drifting_y.iloc[cutoff + 1:] += np.cumsum(
        np.random.default_rng(3).normal(0, step, len(y) - cutoff - 1)
    )
    return {"extreme": (extreme_y, extreme_x), "drifting": (drifting_y, x)}


def _assert_causal_up_to_cutoff(y: pd.Series, x: pd.Series, cutoff: int) -> None:
    """Change both futures after `cutoff`; assert z_score and position at indices
    <= cutoff are unchanged (bit-for-bit, modulo NaN)."""
    base = generate_pairs_signals(y, x)

    for future, (y_pert, x_pert) in _two_futures(y, x, cutoff).items():
        pert = generate_pairs_signals(y_pert, x_pert)
        for col in ("z_score", "position"):
            a = base[col].iloc[: cutoff + 1].to_numpy()
            b = pert[col].iloc[: cutoff + 1].to_numpy()
            # NaNs must line up; finite values must match exactly.
            assert np.array_equal(np.isnan(a), np.isnan(b)), f"{col}: NaN mask diverged before cutoff ({future})"
            mask = ~np.isnan(a)
            np.testing.assert_allclose(
                a[mask], b[mask], rtol=0, atol=0,
                err_msg=f"{col} changed at/before cutoff after a {future} future (lookahead!)",
            )


def _download_yahoo_pair():
    """Fetch a real, historically-correlated ETF pair from Yahoo (EWA/EWC —
    the canonical Australia/Canada resource-economy cointegration example).
    Returns (y, x) aligned Close series, or skips if unavailable."""
    yf = pytest.importorskip("yfinance")
    try:
        data = yf.download(
            ["EWA", "EWC"], start="2016-01-01", end="2021-01-01",
            progress=False, auto_adjust=True,
        )
    except Exception as exc:  # pragma: no cover - network dependent
        pytest.skip(f"yfinance download failed: {exc}")

    if data is None or data.empty or "Close" not in data:
        pytest.skip("yfinance returned no data for EWA/EWC")

    close = data["Close"].dropna()
    if not {"EWA", "EWC"}.issubset(close.columns) or len(close) < 200:
        pytest.skip("insufficient EWA/EWC history from Yahoo")

    # tz-naive index, aligned
    close.index = pd.DatetimeIndex(close.index).tz_localize(None)
    return close["EWA"], close["EWC"]


@pytest.mark.network
def test_pairs_no_lookahead_yahoo_data():
    """PRIMARY: real Yahoo (yfinance) EWA/EWC pair — perturbing the last third
    of history must not change any signal in the first two-thirds."""
    y, x = _download_yahoo_pair()
    cutoff = int(len(y) * 0.66)
    _assert_causal_up_to_cutoff(y, x, cutoff)


def test_pairs_no_lookahead_synthetic_offline():
    """Always-on offline guarantee on a synthetic cointegrated pair."""
    rng = np.random.default_rng(7)
    n = 400
    dates = pd.date_range("2019-01-01", periods=n, freq="B")
    x = np.cumsum(rng.normal(0, 0.5, n)) + 100.0
    spread = np.zeros(n)
    for i in range(1, n):
        spread[i] = 0.9 * spread[i - 1] + rng.normal(0, 0.1)
    y = 0.8 * x + 5.0 + spread
    y_s = pd.Series(y, index=dates)
    x_s = pd.Series(x, index=dates)

    # Cutoff comfortably past the default half_life_lookback (63) warmup prefix.
    _assert_causal_up_to_cutoff(y_s, x_s, cutoff=250)


def test_half_life_lookback_prefix_only_uses_warmup(monkeypatch):
    """The half-life window is derived from the first `half_life_lookback` bars,
    so changing data only AFTER that prefix leaves zscore_window (hence the whole
    pre-cutoff signal) unchanged — a direct check of the fix's mechanism."""
    rng = np.random.default_rng(11)
    n = 300
    dates = pd.date_range("2019-01-01", periods=n, freq="B")
    x = np.cumsum(rng.normal(0, 0.5, n)) + 100.0
    spread = np.zeros(n)
    for i in range(1, n):
        spread[i] = 0.85 * spread[i - 1] + rng.normal(0, 0.1)
    y = 0.7 * x + 3.0 + spread
    y_s = pd.Series(y, index=dates)
    x_s = pd.Series(x, index=dates)

    # Look at what the half-life is fitted on. Changing the future is not enough here:
    # the Kalman filter absorbs a change that starts this early, so a full-history
    # fit can return the same number.
    fitted_on = []
    real = pairs_trading.compute_half_life

    def keep_length(series):
        fitted_on.append(len(series))
        return real(series)

    monkeypatch.setattr(pairs_trading, "compute_half_life", keep_length)
    # Perturb everything after the warmup prefix; the pre-cutoff signal is causal.
    _assert_causal_up_to_cutoff(y_s, x_s, cutoff=63)
    assert fitted_on and set(fitted_on) == {63}


def test_pairs_no_lookahead_inside_the_warmup_prefix():
    """Bars BEFORE the end of the half-life warmup prefix must not see it either.

    The z-score window length is fitted on the first ``half_life_lookback``
    (63) bars, so a z-score at bar 40 computed with that window used bars
    41..62. Perturbing only bars after 40 used to change 36 of the 40 earlier
    z-scores (docs/known_issues/pairs_warmup_prefix_lookahead_2026_11.md).
    """
    rng = np.random.default_rng(1)
    n = 300
    dates = pd.date_range("2020-01-01", periods=n, freq="B")
    x = 100.0 + np.cumsum(rng.normal(0, 1, n))
    spread = np.zeros(n)
    for i in range(1, n):
        spread[i] = 0.8 * spread[i - 1] + rng.normal(0, 1)
    y = 1.5 * x + 5.0 + spread
    y_s = pd.Series(y, index=dates)
    x_s = pd.Series(x, index=dates)
    cutoff = 40
    base = generate_pairs_signals(y_s, x_s)
    # A realistic future (a drifting spread), not an extreme one: the extreme
    # rescale in _assert_causal_up_to_cutoff clamps to the same half-life.
    y_pert = y_s.copy()
    y_pert.iloc[cutoff + 1:] += np.cumsum(rng.normal(0, 3, n - cutoff - 1))
    pert = generate_pairs_signals(y_pert, x_s)
    for col in ("z_score", "position"):
        a = base[col].iloc[: cutoff + 1].to_numpy()
        b = pert[col].iloc[: cutoff + 1].to_numpy()
        assert np.array_equal(np.isnan(a), np.isnan(b)), f"{col}: NaN mask diverged before cutoff"
        mask = ~np.isnan(a)
        np.testing.assert_allclose(a[mask], b[mask], rtol=0, atol=0, err_msg=f"{col} lookahead")
