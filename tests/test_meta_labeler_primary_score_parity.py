"""The meta-labelers' ``primary_score`` training feature is the live score.

``signals/aggregator.py`` queries a meta-labeler with
``primary_score = output.score``. These tests rebuild that score the way the
live pipeline does -- production functions on the bars a cycle run on the
event date would have been served -- and compare it with the column
``scripts/train_meta_labelers.py`` trains on.
"""

from __future__ import annotations

import logging

import numpy as np
import pandas as pd
import pytest

import scripts.train_meta_labelers as trainer
from data.bars_window import serving_lookback_days
from pipeline.production_steps import _compute_xsec_momentum
from processing_engine import ProcessingEngine
from settings import settings
from signals.base import SignalContext
from signals.cross_sectional_momentum import CrossSectionalMomentumSignal
from signals.timeseries_momentum import TimeSeriesMomentumSignal
from volatility.garch import GarchVolatilityEstimator

TS = "timeseries_momentum"
XS = "cross_sectional_momentum"


def _ctx():
    """Neither momentum module reads the bar, fundamentals or macro DTOs."""
    return SignalContext(bar=None, fundamentals=None, macro=None)


def _close(seed, n=620, drift=0.0004, vol=0.015, end="2026-06-30"):
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range(end=end, periods=n)
    return pd.Series(100.0 * np.exp(np.cumsum(rng.normal(drift, vol, n))), index=idx)


def _served(close, asof):
    """The OHLCV frame a live cycle on ``asof`` reads (data/bars_window.py)."""
    start = asof - pd.Timedelta(days=serving_lookback_days())
    c = close.loc[start:asof]
    return pd.DataFrame(
        {"Open": c * 0.999, "High": c * 1.01, "Low": c * 0.99, "Close": c, "Volume": 1e6}
    )


def _live_ts_output(close, asof):
    df = _served(close, asof)
    tech = ProcessingEngine().calculate_technical_metrics({"S": df.copy()})["S"]
    row = pd.Series({
        "ROC_12M": tech["ROC_12M"],
        "GARCH_Vol": GarchVolatilityEstimator().estimate_gjr_garch_volatility(df),
    })
    return TimeSeriesMomentumSignal().compute(row, _ctx())


def _live_xs_outputs(panel, asof):
    """{symbol: SignalOutput} for the symbols the live module could rank."""
    frames = {s: _served(c, asof) for s, c in panel.items()}
    returns, _ = _compute_xsec_momentum(frames)
    module, ctx = CrossSectionalMomentumSignal(), _ctx()
    module.pre_compute(
        pd.DataFrame({"Symbol": list(panel), "XSec_12_1M": [returns.get(s, np.nan) for s in panel]}),
        ctx,
    )
    out = {s: module.compute(pd.Series({"Symbol": s}), ctx) for s in panel}
    return {s: o for s, o in out.items() if not module.is_missing_input(s, o)}


def _trained(signal_id, panel):
    """{symbol: (X, y_primary)} exactly as train_signal builds them."""
    primary = trainer._build_primary_signal_series(signal_id, panel)
    return {
        s: trainer._events_features_labels_for_symbol(c, primary_signal=primary[s])[:2]
        for s, c in panel.items()
    }


def _spread(index, k=6):
    """Up to k dates spread over ``index``, first and last included."""
    return index[np.unique(np.linspace(0, len(index) - 1, k).astype(int))]


# ── Parity with the live score ───────────────────────────────────────────────

@pytest.mark.parametrize("seed", [1, 2])
def test_timeseries_primary_score_is_the_live_score(seed):
    close = _close(seed)
    X, y_primary = _trained(TS, {"S": close})["S"]
    assert len(X) > 10
    for asof in _spread(X.index):
        live = _live_ts_output(close, asof).score
        assert X.loc[asof, "primary_score"] == pytest.approx(live, abs=1e-9), asof
        assert y_primary.loc[asof] == np.sign(live)


def test_cross_sectional_primary_score_is_the_live_score():
    panel = {f"S{i}": _close(10 + i, drift=0.0002 * i) for i in range(6)}
    panel["YOUNG"] = _close(99, n=330)  # reaches 275 bars part-way through
    checked = 0
    for sym, (X, y_primary) in _trained(XS, panel).items():
        for asof in _spread(X.index, k=4):
            live = _live_xs_outputs(panel, asof)[sym].score
            assert X.loc[asof, "primary_score"] == pytest.approx(live, abs=1e-12), (sym, asof)
            assert y_primary.loc[asof] == np.sign(live)
            checked += 1
    assert checked > 20


def test_a_name_too_young_for_the_live_rank_is_neither_scored_nor_ranked():
    """Live ranks a name only from 275 bars; the 12-1m formula alone needs 253."""
    panel = {f"S{i}": _close(20 + i) for i in range(4)}
    panel["YOUNG"] = _close(98, n=300)
    primary = trainer._build_primary_signal_series(XS, panel)
    before, at = panel["YOUNG"].index[273], panel["YOUNG"].index[274]
    assert np.isnan(primary["YOUNG"].loc[before])
    assert np.isfinite(primary["YOUNG"].loc[at])
    for asof in (before, at):
        live = _live_xs_outputs(panel, asof)
        got = {s: v.loc[asof] for s, v in primary.items() if np.isfinite(v.loc[asof])}
        assert got == pytest.approx({s: o.score for s, o in live.items()}, abs=1e-12)


def test_a_name_missing_one_bar_is_still_ranked_as_live_ranks_it():
    """Live takes each name's latest closes, so a hole in one name's history
    must not change every other name's rank that day."""
    panel = {f"S{i}": _close(40 + i) for i in range(5)}
    asof = panel["S0"].index[500]
    panel["S4"] = panel["S4"].drop(asof)
    primary = trainer._build_primary_signal_series(XS, panel)
    live = _live_xs_outputs(panel, asof)
    assert len(live) == 5
    for s in ("S0", "S1", "S2", "S3"):
        assert primary[s].loc[asof] == pytest.approx(live[s].score, abs=1e-12)


def test_flat_median_name_is_not_a_training_event():
    """The middle of an odd cross-section scores exactly 0: no trade, so it
    must not enter the CPCV returns as a 0-return observation."""
    panel = {f"S{i}": _close(50 + i) for i in range(5)}
    scores = trainer._build_primary_signal_series(XS, panel)
    flat = sum(int((scores[s].reindex(trainer._sample_event_dates(c)) == 0).sum())
               for s, c in panel.items())
    assert flat > 0
    for X, y_primary in _trained(XS, panel).values():
        assert (y_primary != 0).all() and (X["primary_score"] != 0).all()


def test_return_below_the_risk_free_rate_trains_as_the_short_it_is_live():
    """Same noise every 252 bars plus a 2% drift: ROC_12M is 2% on every bar,
    a positive return but below the risk-free rate."""
    n = 620
    noise = np.random.default_rng(4).normal(0.0, 0.015, 252)
    noise -= noise.mean()
    level = np.cumsum(np.resize(noise, n)) + np.arange(n) * np.log(1.02) / 252
    close = pd.Series(100.0 * np.exp(level), index=pd.bdate_range("2024-01-01", periods=n))
    assert 0.02 < settings.RISK_FREE_RATE
    _, y_primary = _trained(TS, {"S": close})["S"]
    assert len(y_primary) > 5
    assert (y_primary == -1).all()


# ── Unmeasured inputs ────────────────────────────────────────────────────────

def test_unmeasurable_garch_is_nan_reported_and_not_trained_on(monkeypatch, caplog):
    """The module's 0.0 placeholder for a missing input must not be trained on
    as if it were a real flat score."""
    close = _close(5)
    cut = close.index[450]
    real = GarchVolatilityEstimator.estimate_gjr_garch_volatility
    monkeypatch.setattr(
        GarchVolatilityEstimator, "estimate_gjr_garch_volatility",
        lambda self, df: float("nan") if df.index[-1] <= cut else real(self, df),
    )
    events = trainer._sample_event_dates(close)
    with caplog.at_level(logging.WARNING, logger=trainer.logger.name):
        primary = trainer._build_primary_signal_series(TS, {"S": close})
    lost = events[(events >= close.index[253]) & (events <= cut)]
    assert len(lost) > 0
    assert primary["S"].reindex(lost).isna().all()
    assert "unmeasured" in caplog.text

    X, _, _, _ = trainer._events_features_labels_for_symbol(close, primary_signal=primary["S"])
    assert len(X) > 0 and (X.index > cut).all()


@pytest.mark.parametrize("signal_id", [TS, XS])
def test_history_gap_longer_than_the_served_window_is_unmeasured(signal_id):
    """After a gap longer than the window live serves, live has too few bars to
    score a name although the full history has plenty."""
    n_before, n_after = 300, 300
    values = _close(6, n=n_before + n_after).to_numpy()
    idx = pd.bdate_range("2020-01-01", periods=n_before).append(
        pd.bdate_range("2023-06-01", periods=n_after))
    panel = {s: pd.Series(values * k, index=idx) for s, k in (("A", 1.0), ("B", 2.0))}
    panel["B"] = panel["B"] * np.linspace(1.0, 1.5, len(idx))
    primary = trainer._build_primary_signal_series(signal_id, panel)["A"]
    after = primary[primary.index >= idx[n_before]]
    assert after.iloc[: 250].isna().all()
    assert after.notna().any()


def test_timeseries_score_starts_at_exactly_the_live_history_floor():
    """After the gap the served window restarts, so the 254th bar is the first
    one live can score."""
    idx = pd.bdate_range("2020-01-01", periods=300).append(pd.bdate_range("2023-06-01", periods=300))
    close = pd.Series(_close(6, n=600).to_numpy(), index=idx)
    last_short, first_ok = idx[300 + 252], idx[300 + 253]
    got = trainer._timeseries_momentum_scores("S", close, pd.DatetimeIndex([last_short, first_ok]))
    assert np.isnan(got.loc[last_short])
    assert _live_ts_output(close, last_short).confidence == 0.0
    assert got.loc[first_ok] == pytest.approx(_live_ts_output(close, first_ok).score, abs=1e-9)


def test_history_floor_matches_the_live_constant():
    from engine.advisory import ROC_12M_MIN_BARS

    assert trainer._ROC_12M_MIN_BARS == ROC_12M_MIN_BARS


def test_unknown_signal_id_is_refused():
    with pytest.raises(ValueError, match="nope"):
        trainer._build_primary_signal_series("nope", {"S": _close(7)})


# ── No lookahead ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("signal_id", [TS, XS])
def test_future_prices_do_not_change_past_features(signal_id):
    panel = {f"S{i}": _close(30 + i) for i in range(3)}
    # Cut ON an event: a one-bar lookahead shows only at the last kept bar.
    events = trainer._sample_event_dates(panel["S0"])
    cut = events[events <= panel["S0"].index[480]][-1]
    rng = np.random.default_rng(8)
    changed = {}
    for s, c in panel.items():
        c = c.copy()
        future = c.index > cut
        c[future] = c.loc[cut] * np.exp(np.cumsum(rng.normal(0.01, 0.08, future.sum())))
        changed[s] = c

    before, after = _trained(signal_id, panel), _trained(signal_id, changed)
    for s in panel:
        (Xa, ya), (Xb, yb) = before[s], after[s]
        Xa, Xb = Xa.loc[:cut], Xb.loc[:cut]
        assert len(Xa) > 3
        assert s != "S0" or Xa.index[-1] == cut
        pd.testing.assert_frame_equal(Xa, Xb, check_exact=True)
        pd.testing.assert_series_equal(ya.loc[:cut], yb.loc[:cut], check_exact=True)
        assert not before[s][0].loc[cut:].equals(after[s][0].loc[cut:]), "perturbation had no effect"
