"""Regression tests for the signals sweep leftovers (2026-11): P2, P3, P4, P6.

Source: ``.claude/bug_sweep_signals_2026_11_findings.md``. Write-up:
``docs/known_issues/signals_sweep_leftovers_2026_11.md``.

- P4 ``signals/credibility.py``: a NaN composite passed the clamp as the
  MAXIMUM credibility weight (``max(lo, min(hi, nan))`` is ``hi``).
- P2 ``signals/multifactor.py``: a duplicate ``Symbol`` made ``pre_compute``
  raise ``ValueError`` (``bool()`` of a two-row Series).
- P3 ``signals/multifactor.py``: an unreported (NaN) market cap was labelled
  "microcap" via ``fillna(0.0) < threshold``.
- P6 ``signals/aggregator.py``: ``is_active_in_regime`` raising crashed
  ``aggregate()`` (and ``aggregate_vectorized()``).

Every test here fails on ``origin/main`` @ 13d461e and passes after the fix.
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from data.sentiment_sources import SentimentDocument
from dto_models import MacroEconomicDTO
from settings import settings
from signals import credibility
from signals.aggregator import SignalAggregator
from signals.base import SignalContext, SignalModule, SignalOutput
from signals.multifactor import MultifactorSignal
from signals.registry import SignalRegistry

MACRO = MacroEconomicDTO(yield_curve_10y_2y=0.5, high_yield_oas=3.5, inflation_rate=2.0)


def _ctx() -> SignalContext:
    return SignalContext(bar=None, fundamentals=None, macro=MACRO)


# ---------------------------------------------------------------------------
# P4: a NaN credibility composite gets no boost
# ---------------------------------------------------------------------------
def _doc(followers=None, source="reddit") -> SentimentDocument:
    return SentimentDocument(
        as_of=datetime(2026, 11, 1, tzinfo=timezone.utc), symbol="AAA", source_name=source,
        text_content="x", raw_sentiment_score=0.1, author_handle="h",
        author_followers=followers, account_age_days=10,
    )


def test_p4_nan_followers_gets_minimum_weight_not_maximum():
    score = credibility.score_document(_doc(followers=float("nan")), posts_per_minute=0.0)
    assert math.isnan(score.s_authority)  # the unmeasured sub-score stays visible
    assert score.credibility_weight == credibility._MIN_CREDIBILITY_WEIGHT


def test_p4_nan_llm_verdict_gets_minimum_weight_not_maximum():
    score = credibility.score_document(_doc(followers=5000), posts_per_minute=0.0,
                                       llm_verification=float("nan"))
    assert score.credibility_weight == credibility._MIN_CREDIBILITY_WEIGHT


@pytest.mark.parametrize("bad", [float("inf"), float("-inf")])
def test_p4_infinite_llm_verdict_is_not_measured_either(bad):
    score = credibility.score_document(_doc(followers=5000), posts_per_minute=0.0,
                                       llm_verification=bad)
    assert score.credibility_weight == credibility._MIN_CREDIBILITY_WEIGHT


def test_p4_finite_composite_is_unchanged():
    # Valid inputs: same clamp result as before (all three sub-scores 1.0 -> 1.0;
    # floor followers + bot cadence -> clamped to the floor only when below it).
    assert credibility.score_document(_doc(followers=5000), posts_per_minute=0.0).credibility_weight == 1.0
    mid = credibility.score_document(_doc(followers=None), posts_per_minute=None)
    assert mid.credibility_weight == pytest.approx((0.5 + 0.7 + 1.0) / 3.0)
    assert credibility.score_document(_doc(followers=float("nan"), source="fmp_news")).credibility_weight == 1.0


# ---------------------------------------------------------------------------
# P2 / P3: multifactor pre_compute
# ---------------------------------------------------------------------------
def _mf_universe(n: int = 6) -> pd.DataFrame:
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


def test_p2_duplicate_symbol_keeps_first_and_scores_everyone(caplog):
    uni = _mf_universe()
    dup = uni.iloc[[1]].copy()
    dup["book_to_market"] = 99.0  # a different (later) row for the same symbol
    with_dup = pd.concat([uni, dup], ignore_index=True)

    ctx_dup, ctx_clean = _ctx(), _ctx()
    with caplog.at_level(logging.WARNING, logger="signals.multifactor"):
        MultifactorSignal().pre_compute(with_dup, ctx_dup)  # raised ValueError before
    MultifactorSignal().pre_compute(uni, ctx_clean)

    assert set(ctx_dup.multifactor_scores) == set(uni["Symbol"])
    # First occurrence kept: identical to the universe without the duplicate.
    for sym, entry in ctx_clean.multifactor_scores.items():
        assert ctx_dup.multifactor_scores[sym] == entry
    assert any("S1" in r.getMessage() and "duplicate" in r.getMessage().lower() for r in caplog.records)


def test_p2_duplicate_symbol_does_not_abort_registry_pre_compute():
    reg = SignalRegistry()
    reg.register(MultifactorSignal())
    uni = _mf_universe()
    with_dup = pd.concat([uni, uni.iloc[[0]]], ignore_index=True)
    ctx = _ctx()
    reg.run_pre_compute(with_dup, ctx)
    assert "multifactor" not in reg.last_pre_compute_failed
    assert len(ctx.multifactor_scores) == len(uni)


def test_p3_unreported_market_cap_is_unknown_not_microcap():
    uni = _mf_universe()
    uni.loc[2, "Market Cap"] = np.nan
    uni.loc[2, "log_market_cap"] = np.nan
    ctx = _ctx()
    sig = MultifactorSignal()
    sig.pre_compute(uni, ctx)

    entry = ctx.multifactor_scores["S2"]
    assert entry["excluded_microcap"] is False
    assert entry["excluded_unknown_market_cap"] is True
    # Operator decision 2026-11-26: scored on the other factors, Size left out.
    assert math.isnan(entry["Size_Z"])
    assert math.isfinite(entry["Multifactor_Composite"])

    out = sig.compute(uni.iloc[2], ctx)
    assert out.score != 0.0
    assert "microcap" not in out.explanation
    assert "size factor unavailable" in out.explanation.lower()
    assert "market cap not reported" in out.explanation.lower()
    assert sig.is_missing_input("S2", out) is False


def test_p3_unknown_cap_adds_no_size_tilt_and_leaves_peers_unchanged():
    uni = _mf_universe()
    with_unknown = pd.concat([uni, pd.DataFrame([{
        "Symbol": "UNK", "Market Cap": np.nan, "book_to_market": 5.0, "earnings_yield": 0.5,
        "quality_factor_score": 4.0, "low_vol_score": 0.99, "log_market_cap": np.nan,
    }])], ignore_index=True)
    a, b = _ctx(), _ctx()
    MultifactorSignal().pre_compute(uni, a)
    MultifactorSignal().pre_compute(with_unknown, b)
    for sym, entry in a.multifactor_scores.items():
        assert b.multifactor_scores[sym] == entry
    assert math.isnan(b.multifactor_scores["UNK"]["Size_Z"])


def test_p3_real_microcap_keeps_microcap_label():
    uni = _mf_universe()
    uni.loc[0, "Market Cap"] = 1e6
    uni.loc[0, "log_market_cap"] = np.log(1e6)
    ctx = _ctx()
    sig = MultifactorSignal()
    sig.pre_compute(uni, ctx)
    entry = ctx.multifactor_scores["S0"]
    assert entry["excluded_microcap"] is True
    assert entry["excluded_unknown_market_cap"] is False
    assert "microcap" in sig.compute(uni.iloc[0], ctx).explanation


# ---------------------------------------------------------------------------
# P6: a raising regime gate leaves the module out, never crashes aggregation
# ---------------------------------------------------------------------------
class _Good(SignalModule):
    name = "sweep_good"

    def compute(self, row, context):
        return SignalOutput(score=0.5, confidence=0.5, explanation="DETAIL: good")


class _BrokenGate(SignalModule):
    name = "sweep_broken_gate"

    def is_active_in_regime(self, macro):
        raise RuntimeError("gate exploded")

    def compute(self, row, context):
        return SignalOutput(score=1.0, confidence=1.0, explanation="DETAIL: broken")


class _Inactive(_BrokenGate):
    def is_active_in_regime(self, macro):
        return False


def _agg(second: SignalModule) -> SignalAggregator:
    reg = SignalRegistry()
    reg.register(_Good())
    reg.register(second)
    return SignalAggregator(registry=reg, weights={"sweep_good": 10.0, "sweep_broken_gate": 20.0})


def _frame() -> pd.DataFrame:
    df = pd.DataFrame({"Symbol": ["AAA", "BBB"], "Close": [10.0, 20.0]})
    df.index = df["Symbol"]
    return df


@pytest.fixture
def _no_disabled(monkeypatch):
    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [])


def test_p6_aggregate_treats_raising_gate_as_left_out(_no_disabled, caplog):
    from signals import aggregator as agg_mod

    agg_mod.reset_gate_failure_log()
    row = _frame().iloc[0]
    with caplog.at_level(logging.WARNING, logger="signals.aggregator"):
        broken = _agg(_BrokenGate()).aggregate(row, _ctx())  # raised RuntimeError before
    inactive = _agg(_Inactive()).aggregate(row, _ctx())
    assert broken[0] == inactive[0]
    assert broken[1] == inactive[1]  # score_log: module left out, same lines
    assert broken[5] == inactive[5]
    assert any("sweep_broken_gate" in w and "regime" in w.lower() for w in broken[2])
    assert any("sweep_broken_gate" in r.getMessage() for r in caplog.records)


def test_p6_aggregate_vectorized_treats_raising_gate_as_left_out(_no_disabled):
    broken = _agg(_BrokenGate()).aggregate_vectorized(_frame(), _ctx())
    inactive = _agg(_Inactive()).aggregate_vectorized(_frame(), _ctx())
    for t in ("AAA", "BBB"):
        assert broken[t][0] == inactive[t][0]
        assert broken[t][1] == inactive[t][1]
        assert broken[t][5] == inactive[t][5]
        assert any("sweep_broken_gate" in w and "regime" in w.lower() for w in broken[t][2])


def test_p6_both_paths_agree_on_raising_gate(_no_disabled):
    agg = _agg(_BrokenGate())
    vec = agg.aggregate_vectorized(_frame(), _ctx())
    for t, row in _frame().iterrows():
        assert agg.aggregate(row, _ctx())[0] == vec[t][0]


# ---------------------------------------------------------------------------
# Batch 2 review: a raising gate logs ONE WARNING per module per cycle
# ---------------------------------------------------------------------------
def _gate_warnings(caplog):
    return [r for r in caplog.records
            if r.levelno == logging.WARNING and "sweep_broken_gate.is_active_in_regime" in r.getMessage()]


def test_raising_gate_warns_once_per_cycle_on_the_per_ticker_path(_no_disabled, caplog):
    from signals import aggregator as agg_mod

    agg_mod.reset_gate_failure_log()
    macro = MacroEconomicDTO(yield_curve_10y_2y=0.5, high_yield_oas=3.5, inflation_rate=2.0)
    ctx = SignalContext(bar=None, fundamentals=None, macro=macro)
    with caplog.at_level(logging.DEBUG, logger="signals.aggregator"):
        # The per-ticker fallback builds a NEW aggregator per ticker.
        results = [_agg(_BrokenGate()).aggregate(row, ctx) for _, row in _frame().iterrows()]
    assert len(_gate_warnings(caplog)) == 1
    # Fail-closed behavior and the per-ticker warning line are unchanged.
    for res in results:
        assert any("sweep_broken_gate" in w and "regime" in w.lower() for w in res[2])
    assert sum("sweep_broken_gate.is_active_in_regime" in r.getMessage()
               for r in caplog.records if r.levelno == logging.DEBUG) == 1


def test_raising_gate_warns_again_next_cycle(_no_disabled, caplog):
    from signals import aggregator as agg_mod

    agg_mod.reset_gate_failure_log()
    row = _frame().iloc[0]
    with caplog.at_level(logging.WARNING, logger="signals.aggregator"):
        for _cycle in range(2):  # each cycle has its own macro DTO
            ctx = SignalContext(bar=None, fundamentals=None,
                                macro=MacroEconomicDTO(yield_curve_10y_2y=0.5, high_yield_oas=3.5, inflation_rate=2.0))
            _agg(_BrokenGate()).aggregate(row, ctx)
            _agg(_BrokenGate()).aggregate_vectorized(_frame(), ctx)
    assert len(_gate_warnings(caplog)) == 2


# ---------------------------------------------------------------------------
# Review follow-ups (PR #1460)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("cadence", [float("nan"), float("inf")])
def test_review_nonfinite_cadence_is_unmeasured_not_bot(cadence):
    # Before: max(0.0, 1.0 - nan) = 0.0 -> humanity 0.0 -> is_bot=True.
    assert credibility._score_humanity(cadence) == credibility._score_humanity(None) == 0.7
    score = credibility.score_document(_doc(followers=300), posts_per_minute=cadence)
    assert score.is_bot is False
    assert score.s_humanity == 0.7


def _nat_doc(text: str) -> SentimentDocument:
    return SentimentDocument(
        as_of=pd.NaT, symbol="AAA", source_name="reddit", text_content=text,
        raw_sentiment_score=0.1, author_handle="h", author_followers=300, account_age_days=10,
    )


def test_review_all_nat_batch_does_not_flag_bots():
    # Reachability: a batch whose every as_of is NaT has a NaN span and
    # max(nan, 1.0) keeps it, so every author's cadence came out NaN -> "bot".
    docs = [_nat_doc("x"), _nat_doc("y")]
    cadences = credibility._batch_posts_per_minute(docs)
    assert all(c is not None and math.isnan(c) for c in cadences)
    assert not any(credibility.score_document(d, posts_per_minute=c).is_bot
                   for d, c in zip(docs, cadences))


def test_review_duplicate_symbol_keeps_most_complete_row():
    uni = _mf_universe()
    incomplete = uni.iloc[[1]].copy()
    for col in ("Market Cap", "book_to_market", "earnings_yield", "log_market_cap"):
        incomplete[col] = np.nan
    # The NaN-filled duplicate comes FIRST; the complete row must still win.
    with_dup = pd.concat([incomplete, uni], ignore_index=True)
    a, b = _ctx(), _ctx()
    MultifactorSignal().pre_compute(uni, a)
    MultifactorSignal().pre_compute(with_dup, b)
    assert b.multifactor_scores == a.multifactor_scores
    assert b.multifactor_scores["S1"]["excluded_unknown_market_cap"] is False


def test_review_duplicate_tie_keeps_earliest_row():
    uni = _mf_universe()
    later = uni.iloc[[1]].copy()
    later["book_to_market"] = 99.0  # equally complete -> earliest wins
    a, b = _ctx(), _ctx()
    MultifactorSignal().pre_compute(uni, a)
    MultifactorSignal().pre_compute(pd.concat([uni, later], ignore_index=True), b)
    assert b.multifactor_scores == a.multifactor_scores


def test_review_unknown_cap_line_is_detail_not_warning():
    uni = _mf_universe()
    uni.loc[2, ["Market Cap", "log_market_cap"]] = np.nan
    ctx = _ctx()
    sig = MultifactorSignal()
    sig.pre_compute(uni, ctx)
    out = sig.compute(uni.iloc[2], ctx)
    # Now scored (operator decision 2026-11-26): no WARNING/DETAIL line, a normal
    # score line whose tail says the size factor was unavailable.
    assert not out.explanation.startswith("WARNING:")
    assert "size factor unavailable" in out.explanation
    assert sig.is_missing_input("S2", out) is False


def test_review_single_nat_among_real_timestamps_stays_finite():
    # pandas' max/min skip NaT, so one NaT does not poison the span.
    cadences = credibility._batch_posts_per_minute([_doc(followers=300), _nat_doc("y")])
    assert all(c is not None and math.isfinite(c) for c in cadences)
