"""Non-finite inputs in signals (follow-up to #1460).

Write-up: ``docs/known_issues/signals_sweep_nonfinite_inputs_2026_11.md``.
A ±inf value is unmeasured, like NaN: it must never silence a whole factor,
join a cross-section as a real market cap, or earn full credibility.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from data.sentiment_sources import SentimentDocument
from dto_models import MacroEconomicDTO
from signals import credibility
from signals.base import SignalContext
from signals.multifactor import MultifactorSignal, _zscore_winsorize

MACRO = MacroEconomicDTO(yield_curve_10y_2y=0.5, high_yield_oas=3.5, inflation_rate=2.0)


def _ctx() -> SignalContext:
    return SignalContext(bar=None, fundamentals=None, macro=MACRO)


def _universe(n: int = 6) -> pd.DataFrame:
    rng = np.random.default_rng(3)
    caps = rng.uniform(2e9, 2e11, size=n)
    return pd.DataFrame({
        "Symbol": [f"S{i}" for i in range(n)],
        "Market Cap": caps,
        "book_to_market": rng.uniform(0.1, 1.2, size=n),
        "earnings_yield": rng.uniform(0.0, 0.1, size=n),
        "quality_factor_score": rng.normal(size=n),
        "low_vol_score": rng.uniform(0, 1, size=n),
        "log_market_cap": np.log(caps),
    })


@pytest.mark.parametrize("bad", [np.inf, -np.inf])
def test_one_infinite_cell_does_not_wipe_the_factor(bad):
    s = pd.Series([0.2, 0.5, 0.9, bad], index=list("ABCD"))
    z = _zscore_winsorize(s)
    finite = _zscore_winsorize(s.iloc[:3])
    assert math.isnan(z["D"])
    pd.testing.assert_series_equal(z.iloc[:3], finite)


def test_finite_series_is_bit_identical():
    s = pd.Series([0.2, 0.5, 0.9, np.nan, 1.3], index=list("ABCDE"))
    z = _zscore_winsorize(s)
    valid = s.dropna().sort_index()
    expected = ((s - valid.mean()) / valid.std(ddof=1)).clip(-3.0, 3.0)
    pd.testing.assert_series_equal(z, expected)


@pytest.mark.parametrize("col", ["book_to_market", "earnings_yield", "quality_factor_score",
                                 "low_vol_score", "log_market_cap"])
def test_peer_with_infinite_input_is_scored_like_a_missing_one(col):
    uni = _universe()
    nan_peer, inf_peer = uni.copy(), uni.copy()
    nan_peer.loc[5, col] = np.nan
    inf_peer.loc[5, col] = np.inf
    a, b = _ctx(), _ctx()
    MultifactorSignal().pre_compute(nan_peer, a)
    MultifactorSignal().pre_compute(inf_peer, b)
    for sym in ("S0", "S1", "S2", "S3", "S4"):
        assert b.multifactor_scores[sym] == a.multifactor_scores[sym], sym


@pytest.mark.parametrize("cap", [np.inf, -np.inf])
def test_infinite_market_cap_is_unknown_not_measured(cap):
    uni = _universe()
    uni.loc[2, "Market Cap"] = cap
    ctx = _ctx()
    sig = MultifactorSignal()
    sig.pre_compute(uni, ctx)
    entry = ctx.multifactor_scores["S2"]
    assert entry["excluded_unknown_market_cap"] is True
    assert entry["excluded_microcap"] is False
    out = sig.compute(uni.iloc[2], ctx)
    # Operator decision 2026-11-26: an unknown cap is scored on its other
    # factors (Size left out), not excluded.
    assert math.isnan(entry["Size_Z"])
    assert not sig.is_missing_input("S2", out)
    assert "size factor unavailable" in out.explanation


def _doc(followers) -> SentimentDocument:
    return SentimentDocument(
        as_of=datetime(2026, 11, 1, tzinfo=timezone.utc), symbol="AAA", source_name="reddit",
        text_content="x", raw_sentiment_score=0.1, author_handle="h",
        author_followers=followers, account_age_days=10,
    )


@pytest.mark.parametrize("followers", [float("inf"), float("-inf")])
def test_infinite_followers_earn_no_authority(followers):
    assert math.isnan(credibility._score_authority(followers))
    score = credibility.score_document(_doc(followers), posts_per_minute=0.0)
    assert score.credibility_weight == credibility._MIN_CREDIBILITY_WEIGHT


@pytest.mark.parametrize("followers,expected", [(None, 0.5), (0, 0.1), (50, 0.1), (5000, 1.0), (10**6, 1.0)])
def test_finite_followers_unchanged(followers, expected):
    assert credibility._score_authority(followers) == expected
