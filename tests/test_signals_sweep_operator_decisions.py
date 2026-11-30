"""Operator decisions of 2026-11-26 on the signals sweep (P3, P5, P8).

* multifactor: a name with no reported market cap is scored on its other
  factors (Size left out, composite renormalised); names WITH a cap are
  bit-identical to before.
* aggregator: the vectorized meta-label hard gate only fires for modules with
  a registered labeler, exactly like ``aggregate()``.
* sentiment_index: docstring-only fix, the math (``w1 * news`` when the review
  term is missing) is pinned here.

Plan/walkthrough: ``.claude/signals_sweep_operator_decisions_*.md``.
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime
from pathlib import Path
from typing import List

import numpy as np
import pandas as pd
import pytest

from dto_models import FundamentalDataDTO, MacroEconomicDTO, MarketBarDTO
from settings import settings
from signals import SignalAggregator
from signals import sentiment_index
from signals.base import SignalContext, SignalModule, SignalOutput
from signals.multifactor import MultifactorSignal, _zscore_winsorize
from signals.registry import SignalRegistry

_FACTOR_KEYS = ("Value_Z", "Quality_Z", "LowVol_Z", "Size_Z", "Multifactor_Composite")


# ---------------------------------------------------------------------------
# Item 1: multifactor, no market cap
# ---------------------------------------------------------------------------
def _ctx() -> SignalContext:
    return SignalContext(bar=None, fundamentals=None, macro=None)


def _universe(n: int = 40, n_nocap: int = 6, seed: int = 11) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    caps = rng.uniform(2e9, 2e11, size=n)
    df = pd.DataFrame({
        "Symbol": [f"S{i:02d}" for i in range(n)],
        "Market Cap": caps,
        "book_to_market": rng.uniform(0.1, 1.2, size=n),
        "earnings_yield": rng.uniform(0.0, 0.1, size=n),
        "quality_factor_score": rng.normal(size=n),
        "low_vol_score": rng.uniform(0, 1, size=n),
        "log_market_cap": np.log(caps),
    })
    df.loc[df.index[:2], "book_to_market"] = np.nan  # partial gaps, caps present
    df.loc[5, ["Market Cap", "log_market_cap"]] = [1e6, np.log(1e6)]  # a real microcap
    df.loc[list(range(n - n_nocap, n)), ["Market Cap", "log_market_cap"]] = np.nan
    return df


def _run(df: pd.DataFrame):
    ctx = _ctx()
    sig = MultifactorSignal()
    sig.pre_compute(df, ctx)
    outs = {str(r["Symbol"]): sig.compute(r, ctx) for _, r in df.iterrows()}
    return sig, ctx.multifactor_scores, outs


def _digest(scores, outs, symbols) -> str:
    h = hashlib.sha256()
    for sym in sorted(symbols):
        for k in _FACTOR_KEYS:
            h.update(float(scores[sym][k]).hex().encode())
        h.update(float(outs[sym].score).hex().encode())
        h.update(outs[sym].explanation.encode())
    return h.hexdigest()


# sha256 of the names WITH a market cap (microcap excluded), computed on
# origin/main's signals/multifactor.py (before this change) over _universe().
# It hashes float.hex() of every value, so it is reproducible only on a
# numpy build and CPU path that round every last bit the same way (the Linux
# x86_64 one that made it does; macOS arm64 does not), so it now pins the golden
# file below, not a live run.
_PRE_CHANGE_CAPPED_DIGEST = "fdb80b7c050bc03399294ad581ee4ca9db52aa39e5b31622918ee298a3aea77f"

# The pre-change numbers themselves, captured on Linux (where the live run
# reproduces _PRE_CHANGE_CAPPED_DIGEST exactly). See its "_meta" key.
_PRE_CHANGE_GOLDEN = Path(__file__).parent / "fixtures" / "multifactor_capped_pre_change_golden.json"

# Cross-platform float tolerance. numpy's mean/std/log/tanh loops are
# vectorized differently on x86_64 and arm64, so the last bit or two of a
# value can differ between machines. Rounding every input of _universe() by up
# to +-4 ulps moved no value by more than 2.7e-14 absolute (1.6e-12 relative,
# on the name whose score is 0.0044), so atol=1e-12 is about 40x that noise
# while any real change to the multifactor math moves values by far more.
_GOLDEN_RTOL = 1e-12
_GOLDEN_ATOL = 1e-12


def _load_pre_change_golden():
    names = json.loads(_PRE_CHANGE_GOLDEN.read_text(encoding="utf-8"))["names"]
    scores = {sym: {k: row[k] for k in _FACTOR_KEYS} for sym, row in names.items()}
    outs = {
        sym: SignalOutput(score=row["score"], confidence=abs(row["score"]), explanation=row["explanation"])
        for sym, row in names.items()
    }
    return scores, outs


def test_pre_change_golden_is_the_pinned_pre_change_output():
    """The golden file holds exactly the numbers #1506 hashed: re-hashing it
    gives the pre-change digest on any platform (no numpy math involved)."""
    scores, outs = _load_pre_change_golden()
    assert len(scores) == 33
    assert _digest(scores, outs, list(scores)) == _PRE_CHANGE_CAPPED_DIGEST


def test_names_with_a_market_cap_are_bit_identical_to_before():
    """Names with a market cap score the same as before the no-cap change.

    Compared value by value with a tolerance that only absorbs last-bit
    platform differences; the explanation text (rounded to 1-3 decimals, every
    value at least 1e-5 away from a rounding boundary) must match exactly.
    """
    df = _universe()
    _, scores, outs = _run(df)
    capped = [s for s, c in zip(df["Symbol"], df["Market Cap"]) if np.isfinite(c) and c >= 1e8]
    assert len(capped) == 33
    golden_scores, golden_outs = _load_pre_change_golden()
    assert sorted(capped) == sorted(golden_scores)
    for sym in sorted(capped):
        actual = [float(scores[sym][k]) for k in _FACTOR_KEYS] + [float(outs[sym].score)]
        expected = [float(golden_scores[sym][k]) for k in _FACTOR_KEYS] + [float(golden_outs[sym].score)]
        np.testing.assert_allclose(actual, expected, rtol=_GOLDEN_RTOL, atol=_GOLDEN_ATOL, err_msg=sym)
        assert outs[sym].explanation == golden_outs[sym].explanation, sym


def test_no_cap_names_are_scored_on_the_other_factors():
    df = _universe()
    sig, scores, outs = _run(df)
    nocap = [s for s, c in zip(df["Symbol"], df["Market Cap"]) if not np.isfinite(c)]
    assert len(nocap) == 6
    changed = 0
    for sym in nocap:
        e = scores[sym]
        assert e["excluded_unknown_market_cap"] is True and e["excluded_microcap"] is False
        assert math.isnan(e["Size_Z"])
        assert math.isfinite(e["Multifactor_Composite"])
        out = outs[sym]
        assert out.score != 0.0
        assert not sig.is_missing_input(sym, out)
        assert "size factor unavailable" in out.explanation
        assert "Size=n/a" in out.explanation
        changed += out.score != 0.0
    assert changed == 6  # all 6 of the 40-name fixture's no-cap names change from 0.0


def test_no_cap_composite_is_the_mean_over_the_available_factors():
    df = _universe()
    _, scores, _ = _run(df)
    known = df[np.isfinite(df["Market Cap"]) & (df["Market Cap"] >= 1e8)]
    stats = {}
    for col in ("book_to_market", "earnings_yield", "quality_factor_score", "low_vol_score"):
        v = known[col].dropna()
        stats[col] = (v.sort_index().mean(), v.sort_index().std(ddof=1))

    def z(col, x):
        return float(np.clip((x - stats[col][0]) / stats[col][1], -3, 3))

    sym = "S39"
    row = df[df["Symbol"] == sym].iloc[0]
    value = np.mean([z("book_to_market", row["book_to_market"]), z("earnings_yield", row["earnings_yield"])])
    expected = np.mean([value, z("quality_factor_score", row["quality_factor_score"]),
                        z("low_vol_score", row["low_vol_score"])])
    assert scores[sym]["Multifactor_Composite"] == pytest.approx(expected, abs=1e-12)


def test_missing_cap_is_never_ranked_as_zero_cap():
    """The size rank of the known-cap names ignores the no-cap name entirely,
    even when its log_market_cap column holds a (bogus) tiny finite number."""
    df = _universe()
    bogus = df.copy()
    nocap_idx = bogus.index[bogus["Market Cap"].isna()]
    bogus.loc[nocap_idx, "log_market_cap"] = -50.0  # would be the smallest cap
    _, a, _ = _run(df)
    _, b, outs_b = _run(bogus)
    for sym in df["Symbol"]:
        for k in _FACTOR_KEYS:
            assert (a[sym][k] == b[sym][k]) or (math.isnan(a[sym][k]) and math.isnan(b[sym][k])), (sym, k)
    for sym in df.loc[nocap_idx, "Symbol"]:
        assert math.isnan(b[sym]["Size_Z"])


def test_perturbing_a_no_cap_name_leaves_every_capped_name_bit_identical():
    df = _universe()
    mutated = df.copy()
    nocap_idx = mutated.index[mutated["Market Cap"].isna()]
    mutated.loc[nocap_idx, ["book_to_market", "earnings_yield", "quality_factor_score", "low_vol_score"]] = [
        99.0, 9.0, 50.0, 0.0]
    _, a, oa = _run(df)
    _, b, ob = _run(mutated)
    capped = [s for s, c in zip(df["Symbol"], df["Market Cap"]) if np.isfinite(c)]
    assert _digest(a, oa, capped) == _digest(b, ob, capped)


def test_microcap_with_a_known_cap_is_still_excluded():
    df = _universe()
    sig, scores, outs = _run(df)
    e = scores["S05"]
    assert e["excluded_microcap"] is True and e["excluded_unknown_market_cap"] is False
    assert outs["S05"].score == 0.0
    assert "microcap" in outs["S05"].explanation
    assert sig.is_missing_input("S05", outs["S05"]) is True


def test_no_cap_name_with_no_other_factor_stays_neutral_not_fabricated():
    df = _universe()
    sym_idx = df.index[-1]
    df.loc[sym_idx, ["book_to_market", "earnings_yield", "quality_factor_score", "low_vol_score"]] = np.nan
    sig, scores, outs = _run(df)
    sym = df.loc[sym_idx, "Symbol"]
    assert math.isnan(scores[sym]["Multifactor_Composite"])
    assert outs[sym].score == 0.0 and sig.is_missing_input(sym, outs[sym])


def test_vectorized_and_per_ticker_paths_agree_on_no_cap_names():
    df = _universe()
    ctx = _ctx()
    sig = MultifactorSignal()
    sig.pre_compute(df, ctx)
    vec = sig.compute_vectorized(df, ctx)  # the module has no override: scalar fallback
    for i, (_, row) in enumerate(df.iterrows()):
        o = sig.compute(row, ctx)
        assert vec["score"].iloc[i] == o.score
        assert vec["explanation"].iloc[i] == o.explanation


def test_zscore_winsorize_is_unchanged():
    s = pd.Series([1.0, 2.0, 4.0, np.nan, np.inf, 8.0], index=list("abcdef"))
    z = _zscore_winsorize(s)
    fin = s.replace(np.inf, np.nan).dropna()
    expected = ((fin - fin.mean()) / fin.std(ddof=1)).clip(-3, 3)
    assert z.dropna().to_dict() == expected.to_dict()
    assert z["e"] != z["e"]  # inf -> NaN


# ---------------------------------------------------------------------------
# Item 2: aggregator vectorized hard gate
# ---------------------------------------------------------------------------
def _agg_ctx() -> SignalContext:
    bar = MarketBarDTO(datetime(2026, 11, 13), "T", 100.0, 101.0, 99.0, 100.0, 1_000_000)
    fund = FundamentalDataDTO(ticker="T", pe_ratio=None, pb_ratio=None, dividend_yield=0.0,
                              book_value=0.0, eps_trailing=0.0, dividend_growth_rate=0.0,
                              payout_ratio=0.0, sector="Technology", company_name="T")
    macro = MacroEconomicDTO(yield_curve_10y_2y=0.5, high_yield_oas=3.5, inflation_rate=2.0)
    return SignalContext(bar=bar, fundamentals=fund, macro=macro)


class _Placeholder(SignalModule):
    required_features: List[str] = []

    def __init__(self, name, score, meta):
        self.name, self._score, self._meta = name, score, meta

    def compute(self, row, context):
        return SignalOutput(score=self._score, confidence=1.0, explanation=f"{self.name}",
                            meta_label_proba=self._meta)


@pytest.fixture
def _agg_settings(monkeypatch):
    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [])
    monkeypatch.setattr(settings, "REGIME_SIGNAL_WEIGHTS", {})


def _agg(meta, extra_meta=1.0):
    reg = SignalRegistry()
    reg.register(_Placeholder("unlabelled", 0.5, meta))
    reg.register(_Placeholder("other", 0.2, extra_meta))
    return SignalAggregator(reg, weights={"unlabelled": 10.0, "other": 10.0})


def _universe_df(*syms):
    return pd.DataFrame({"Symbol": list(syms), "ticker": list(syms)}, index=list(syms))


def test_low_placeholder_proba_without_a_labeler_is_not_gated_on_either_path(_agg_settings):
    assert settings.META_LABEL_MIN_CONFIDENCE > 0.05
    agg = _agg(meta=0.05)
    df = _universe_df("T")
    row = agg.aggregate(df.loc["T"], _agg_ctx())
    vec = agg.aggregate_vectorized(df, _agg_ctx())["T"]
    # Not hard-gated: composite is the geometric mean of (0.05, 1.0), not 0.0.
    expected = math.exp(math.log(0.05) / 2)
    assert row[5] == pytest.approx(expected)
    assert vec[5] == pytest.approx(expected)
    assert vec[5] == row[5]


def test_registered_labeler_below_threshold_still_hard_gates_both_paths(_agg_settings, monkeypatch):
    from signals import aggregator as agg_mod

    class _Labeler:
        def predict_proba(self, df):
            return pd.Series(0.01, index=df.index)

    class _Reg:
        _labelers = {"unlabelled": _Labeler()}

        def has(self, name):
            return name in self._labelers

        def get_proba(self, name, feat_row):
            return 0.01

    monkeypatch.setattr(agg_mod, "_get_meta_registry", lambda: _Reg())
    agg = _agg(meta=1.0)
    df = _universe_df("T")
    assert agg.aggregate(df.loc["T"], _agg_ctx())[5] == 0.0
    assert agg.aggregate_vectorized(df, _agg_ctx())["T"][5] == 0.0


# ---------------------------------------------------------------------------
# Item 3: sentiment index math pinned (docstring-only change)
# ---------------------------------------------------------------------------
def test_missing_review_returns_w1_times_news_not_renormalised():
    out = sentiment_index._score_day({"news_mean_score": 0.5, "comment_mean_score": float("nan")}, 0.4, 0.1)
    assert out["s_t"] == pytest.approx(0.4 * 0.5)
    assert out["degraded_reason"] == "review_unavailable"


def test_sentiment_docstring_states_the_neutral_review_behaviour():
    doc = sentiment_index.__doc__
    assert "NOT renormalised" in doc and "scored as a neutral" in doc
    assert "NEVER ``w1*news + w2*0``" not in doc
