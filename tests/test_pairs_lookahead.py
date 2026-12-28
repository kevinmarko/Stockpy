"""No-lookahead perturbation tests for signals.pairs_trading.generate_pairs_signals.

The pairs signal was previously subtly non-causal: `compute_half_life` ran over
the ENTIRE spread series and the resulting half-life set the rolling z-score
window length applied across all of history, so the window at an early bar `t`
depended on data dated after `t`. The half-life is now refitted at every bar on
the spread up to that bar, and there is no z-score before bar 500.

These tests prove the whole pipeline (forward-filter hedge → spread →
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

from signals.pairs_trading import generate_pairs_signals


def _two_futures(y: pd.Series, x: pd.Series, cutoff: int) -> dict:
    """Two different versions of what happens after ``cutoff``.

    An extreme future alone is not enough: the half-life that sets the z-score
    window can come out the same for it, which hid a full-history half-life. A
    drifting future of ordinary size moves the half-life.
    """
    extreme_y, extreme_x = y.copy(), x.copy()
    extreme_y.iloc[cutoff + 1:] = extreme_y.iloc[cutoff + 1:] * 5.0 + 1000.0
    extreme_x.iloc[cutoff + 1:] = extreme_x.iloc[cutoff + 1:] * 0.2 + 500.0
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


def _synthetic_pair(seed: int, n: int, rho: float, beta: float) -> tuple[pd.Series, pd.Series]:
    """Prices whose logs are cointegrated, with an AR(1) spread."""
    rng = np.random.default_rng(seed)
    dates = pd.date_range("2019-01-01", periods=n, freq="B")
    log_x = np.log(100.0) + np.cumsum(rng.normal(0, 0.012, n))
    spread = np.zeros(n)
    for i in range(1, n):
        spread[i] = rho * spread[i - 1] + rng.normal(0, 0.008)
    return (
        pd.Series(np.exp(0.5 + beta * log_x + spread), index=dates),
        pd.Series(np.exp(log_x), index=dates),
    )


def test_pairs_no_lookahead_synthetic_offline():
    """Always-on offline guarantee on a synthetic cointegrated pair."""
    y, x = _synthetic_pair(seed=7, n=1000, rho=0.9, beta=0.8)
    cutoff = 750
    # Comfortably past the first signal, and with positions to compare.
    assert (generate_pairs_signals(y, x)["position"].iloc[: cutoff + 1] != 0).any()
    _assert_causal_up_to_cutoff(y, x, cutoff=cutoff)


def test_half_life_at_a_bar_uses_only_the_spread_so_far():
    """The z-score window comes from the half-life column, so look at that column.

    A full-history fit could return the same number for two different futures;
    a fit on a longer history at the last bar must differ from an earlier one.
    """
    y, x = _synthetic_pair(seed=11, n=900, rho=0.85, beta=0.7)
    full = generate_pairs_signals(y, x)["half_life"]
    for end in (500, 640, 899):
        prefix = generate_pairs_signals(y.iloc[: end], x.iloc[: end])["half_life"]
        assert np.isfinite(prefix.iloc[-1])
        pd.testing.assert_series_equal(prefix, full.iloc[: end], check_exact=True)
    assert full.iloc[499] != full.iloc[899]


def test_pairs_no_lookahead_inside_the_warmup_prefix():
    """Bars BEFORE the first half-life is fitted must not see it either.

    The z-score window length used to be fitted on the first 63 bars and
    applied inside them, so a z-score at bar 40 used bars 41..62
    (docs/known_issues/pairs_warmup_prefix_lookahead_2026_11.md). Now nothing
    is reported there at all.
    """
    y, x = _synthetic_pair(seed=1, n=800, rho=0.8, beta=1.5)
    for cutoff in (40, 300, 498):
        early = generate_pairs_signals(y, x).iloc[: cutoff + 1]
        assert early[["half_life", "z_score", "rolling_p"]].isna().all().all()
        assert (early["position"] == 0.0).all()
        _assert_causal_up_to_cutoff(y, x, cutoff=cutoff)
