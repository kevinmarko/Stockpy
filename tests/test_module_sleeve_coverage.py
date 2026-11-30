"""tests/test_module_sleeve_coverage.py

Module paper sleeves must test every stock-picking signal module
(``execution/module_sleeves.py``; plan
``.claude/module_sleeve_coverage_implementation_plan.md``).

Measured on the live system 2026-11-30: only 8 of 18 sleeves ever traded.

* Binary / few-valued per-stock signals (aroon_trend, macd_momentum,
  relative_strength: +1 / -1; dividend_quality: +0.4 / 0 / -1;
  graham_value: +1 / -0.33 / -0.67) were skipped as "no cross-sectional
  dispersion" because their many positives all tie, although they separate
  positives from the rest: a real selection. Only a module that scores EVERY
  symbol the same is market-level.
* Ties at the cutoff keep the names the sleeve holds first (no daily churn),
  then a per-session hash; selection stays pure and deterministic.
* forecast_alignment / lgbm_ranker with no recordable score now say why
  (payload ``unscored``), and the overlay modules (macro_regime,
  regime_multiplier, edge_garch) say what they are in the skip reason.
* The sleeves' gross cap admits new orders round-robin, so a tight cap no
  longer starves the sleeves that sort last.
"""
from __future__ import annotations

import random
from datetime import date, datetime
from typing import Any, Dict

import pandas as pd
import pytest

import execution.module_sleeves as ms
from execution.forward_test_sleeves import PlannedOrder, SleevePlan, apply_gross_cap

SESSION = date(2026, 11, 23)
K = 5


def _universe(n: int = 127):
    return [f"S{i:03d}" for i in range(n)]


def _scores(spec):
    """spec: [(count, value), ...] over a fixed symbol list."""
    syms = _universe(sum(c for c, _ in spec))
    out: Dict[str, float] = {}
    i = 0
    for count, value in spec:
        for _ in range(count):
            out[syms[i]] = value
            i += 1
    return out


# Live latest-day distributions (n / zero / positive / negative / unique).
BINARY = {
    "aroon_trend": [(27, 1.0), (100, -1.0)],
    "macd_momentum": [(45, 1.0), (80, -1.0)],
    "relative_strength": [(76, 1.0), (49, -1.0)],
}
FEW_VALUED = {
    "dividend_quality": [(24, 0.0), (72, 0.4), (25, -1.0)],
    "graham_value": [(33, 1.0), (60, -10.0 / 15.0), (29, -5.0 / 15.0)],
}


def _sel(module, scores, **kw):
    kw.setdefault("k", K)
    kw.setdefault("session_date", SESSION)
    kw.setdefault("max_hold_days", 10)
    return ms.select_top_k(module, scores, **kw)


# ---------------------------------------------------------------------------
# Tied positives that separate from the rest are a selection
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("module,spec", list(BINARY.items()) + list(FEW_VALUED.items()))
def test_tied_positive_signal_picks_k_names(module, spec):
    scores = _scores(spec)
    sel = _sel(module, scores)
    assert sel.skip is None, sel.skip
    top = max(scores.values())
    assert len(sel.targets) == K
    assert all(scores[s] == top for s in sel.target_symbols)
    assert [t["rank"] for t in sel.targets] == [1, 2, 3, 4, 5]
    # The tie is disclosed, never silent.
    assert sel.note and "tied" in sel.note


@pytest.mark.parametrize("module,spec", list(BINARY.items()) + list(FEW_VALUED.items()))
def test_tie_pick_is_deterministic_and_order_free(module, spec):
    scores = _scores(spec)
    shuffled = list(scores.items())
    random.Random(7).shuffle(shuffled)
    a = _sel(module, scores)
    b = _sel(module, dict(shuffled))
    assert a.target_symbols == b.target_symbols
    tied = [s for s, v in scores.items() if v == max(scores.values())]
    expected = sorted(tied, key=lambda s: ms._tiebreak(SESSION, module, s))[:K]
    assert a.target_symbols == expected


def test_tie_pick_ignores_names_outside_the_top_score():
    """Lookahead / leakage: changing any non-top score (or adding names below
    the top) never changes which tied names are picked."""
    scores = _scores(BINARY["aroon_trend"])
    base = _sel("aroon_trend", scores).target_symbols
    perturbed = {s: (v if v > 0 else -0.37) for s, v in scores.items()}
    perturbed.update({"ZZZ1": -1.0, "ZZZ2": 0.0})
    assert _sel("aroon_trend", perturbed).target_symbols == base


def test_ties_keep_held_names_before_new_ones():
    scores = _scores(BINARY["aroon_trend"])
    tied = sorted(s for s, v in scores.items() if v > 0)
    by_hash = sorted(tied, key=lambda s: ms._tiebreak(SESSION, "aroon_trend", s))
    held_syms = by_hash[-3:]  # the hash alone would never pick these
    held = {s: datetime(2026, 11, 20, 15) for s in held_syms}
    sel = _sel("aroon_trend", scores, held=held)
    assert sel.skip is None
    assert sel.target_symbols[:3] == sorted(held_syms, key=lambda s: ms._tiebreak(
        SESSION, "aroon_trend", s))
    assert sel.target_symbols[3:] == by_hash[:2]
    assert sel.exit_reasons == {}
    assert "3 kept as held" in sel.note


def test_held_name_past_max_hold_is_not_kept_by_the_tie_rule():
    scores = _scores(BINARY["aroon_trend"])
    tied = sorted(s for s, v in scores.items() if v > 0)
    old = tied[0]
    sel = _sel("aroon_trend", scores, held={old: datetime(2026, 11, 2, 15)})
    assert old not in sel.target_symbols
    assert sel.exit_reasons == {old: ms.CLOSE_MAX_HOLD}
    assert len(sel.targets) == K


def test_held_negative_name_still_exits():
    scores = _scores(BINARY["aroon_trend"])
    loser = next(s for s, v in scores.items() if v < 0)
    sel = _sel("aroon_trend", scores, held={loser: datetime(2026, 11, 20, 15)})
    assert loser not in sel.target_symbols
    assert sel.exit_reasons == {loser: ms.CLOSE_LEFT_TOP_K}


def test_strict_ranking_has_no_tie_note():
    sel = _sel("rsi_extremes", {"A": 0.9, "B": 0.8, "C": 0.7, "D": 0.6, "E": 0.5, "F": 0.4})
    assert sel.target_symbols == ["A", "B", "C", "D", "E"] and sel.note is None


# ---------------------------------------------------------------------------
# Market-level and overlay modules: honest skip reasons
# ---------------------------------------------------------------------------

def test_every_symbol_the_same_is_market_level():
    held = {"S001": datetime(2026, 11, 20, 15)}
    sel = _sel("macro_regime", {s: 10.0 / 45.0 for s in _universe()}, held=held,
               sleeve_note="a market-level overlay")
    assert sel.skip.startswith("market-level signal")
    assert "dispersion" in sel.skip and "a market-level overlay" in sel.skip
    assert sel.target_symbols == ["S001"] and sel.exit_reasons == {}


def test_registry_declares_the_overlay_modules():
    notes = ms.module_sleeve_notes()
    assert set(notes) == {"macro_regime", "regime_multiplier", "edge_garch"}
    assert "market-level" in notes["macro_regime"]
    assert "sizing overlay" in notes["regime_multiplier"]
    assert "risk penalty" in notes["edge_garch"]


def test_overlay_skip_reasons_name_the_module_role():
    notes = ms.module_sleeve_notes()
    sels = ms.select_all(
        {"regime_multiplier": {s: 0.0 for s in _universe()},
         "edge_garch": _scores([(83, 0.0), (44, -20.0 / 35.0)]),
         "macro_regime": {s: 10.0 / 45.0 for s in _universe()}},
        modules=["regime_multiplier", "edge_garch", "macro_regime"], held_by_sleeve={},
        k=K, session_date=SESSION, max_hold_days=10, notes=notes)
    rm = sels["module/regime_multiplier"].skip
    assert rm.startswith("all scores zero or unmeasured") and "sizing overlay" in rm
    eg = sels["module/edge_garch"].skip
    assert eg.startswith("no positive score this session (127 scored: 83 zero, 44 negative)")
    assert "risk penalty" in eg
    assert sels["module/macro_regime"].skip.startswith("market-level signal")
    assert "market-level regime overlay" in sels["module/macro_regime"].skip


def test_edge_garch_still_trades_when_it_does_rank_names():
    """The note never forces a skip: a positive edge_garch name is bought."""
    scores = _scores([(80, 0.0), (44, -20.0 / 35.0)]) | {"EDGE": 15.0 / 35.0}
    sel = _sel("edge_garch", scores, sleeve_note=ms.module_sleeve_notes()["edge_garch"])
    assert sel.skip is None and sel.target_symbols == ["EDGE"]


def test_live_distributions_trade_13_of_18():
    """The 2026-11-30 picture: 8 trading sleeves + these 5 = 13; the five
    non-pickers keep honest reasons."""
    scores = {m: _scores(spec) for m, spec in {**BINARY, **FEW_VALUED}.items()}
    scores["edge_garch"] = _scores([(83, 0.0), (44, -20.0 / 35.0)])
    scores["regime_multiplier"] = {s: 0.0 for s in _universe()}
    scores["macro_regime"] = {s: 10.0 / 45.0 for s in _universe()}
    unscored = {"forecast_alignment": "127 of 127 outputs were missing-input placeholders: "
                                      "'0pts: No usable forecast (missing or fallback); neutral'",
                "lgbm_ranker": "127 of 127 outputs were missing-input placeholders: model x"}
    sels = ms.select_all(scores, modules=list(scores) + list(unscored), held_by_sleeve={}, k=K,
                         session_date=SESSION, max_hold_days=10, unscored=unscored,
                         notes=ms.module_sleeve_notes())
    trading = sorted(s for s, v in sels.items() if v.targets and s != ms.CONTROL_SLEEVE_ID)
    assert trading == sorted(f"module/{m}" for m in {**BINARY, **FEW_VALUED})
    for m in unscored:
        skip = sels[f"module/{m}"].skip
        assert skip.startswith("no scores this cycle: ") and unscored[m] in skip


# ---------------------------------------------------------------------------
# Unscored reasons: from the module outputs to the payload
# ---------------------------------------------------------------------------

class _Out:
    def __init__(self, score, explanation="", confidence=1.0):
        self.score = score
        self.explanation = explanation
        self.confidence = confidence
        self.meta_label_proba = 1.0


class _Ctx:
    def __init__(self):
        self.context_extras: Dict[str, Any] = {}
        self.dashboard_df = pd.DataFrame()


def test_publish_names_why_a_module_has_no_rows(monkeypatch):
    from pipeline import production_steps as ps
    from signals import forecast_alignment as fa
    from signals.registry import global_registry

    lgbm = global_registry.get("lgbm_ranker")
    monkeypatch.setattr(lgbm, "_measured_tickers", frozenset(), raising=False)
    monkeypatch.setattr(lgbm, "_unscored_reason", "lgbm_ranker model is not deployable",
                        raising=False)
    monkeypatch.setattr(global_registry, "last_pre_compute_skipped", frozenset({"news_catalyst"}),
                        raising=False)
    monkeypatch.setattr(global_registry, "last_pre_compute_failed", frozenset(), raising=False)
    vec = {}
    for i, sym in enumerate(("AAA", "BBB", "CCC")):
        vec[sym] = (None, None, None, None, {
            "forecast_alignment": _Out(0.0, fa.NO_USABLE_FORECAST_EXPLANATION),
            "lgbm_ranker": _Out(0.0, "LGBM cross-sectional rank=0.500"),
            "news_catalyst": _Out(0.0),
            "aroon_trend": _Out(1.0 if i else -1.0, "+pts"),
        })
    c = _Ctx()
    ps._publish_module_scores(c, vec)
    payload = c.context_extras[ps._SIGNAL_MODULE_SCORES_KEY]
    assert set(payload["scores"]) == {"aroon_trend"}
    un = payload["unscored"]
    assert un["forecast_alignment"].startswith("3 of 3 outputs were missing-input placeholders")
    assert fa.NO_USABLE_FORECAST_EXPLANATION in un["forecast_alignment"]
    assert un["lgbm_ranker"].endswith("lgbm_ranker model is not deployable")
    assert un["news_catalyst"] == "operator-disabled (DISABLED_SIGNAL_MODULES)"
    assert "aroon_trend" not in un


def test_publish_without_drops_has_no_unscored_block(monkeypatch):
    from pipeline import production_steps as ps
    from signals.registry import global_registry

    monkeypatch.setattr(global_registry, "last_pre_compute_skipped", frozenset(), raising=False)
    monkeypatch.setattr(global_registry, "last_pre_compute_failed", frozenset(), raising=False)
    c = _Ctx()
    ps._publish_module_scores(c, {"AAA": (None, None, None, None, {"aroon_trend": _Out(1.0)})})
    assert "unscored" not in c.context_extras[ps._SIGNAL_MODULE_SCORES_KEY]


def test_lgbm_ranker_reports_why_it_measured_nothing(monkeypatch):
    import signals.lgbm_ranker as lr
    from signals.base import SignalContext

    mod = lr.LGBMRankerSignal()
    monkeypatch.setattr(lr, "_registry_deployable", lambda: False)
    ctx = SignalContext(bar=None, fundamentals=None, macro=None)
    mod.pre_compute(pd.DataFrame({"Symbol": ["AAA", "BBB"]}), ctx)
    assert ctx.lgbm_scores == {}
    assert "not deployable" in mod.unscored_reason()
    # Scores are unchanged by the disclosure: still the neutral 0.0.
    out = mod.compute(pd.Series({"Symbol": "AAA"}), ctx)
    assert out.score == 0.0 and mod.is_missing_input("AAA", out)


def test_signal_module_default_has_no_note_or_reason():
    from signals.registry import global_registry

    mod = global_registry.get("aroon_trend")
    assert mod.sleeve_note == "" and mod.unscored_reason() is None


def test_unscored_block_reaches_the_sleeve_skip():
    payload = {"scores": {"aroon_trend": {"A": 1.0}},
               "unscored": {"lgbm_ranker": "model not deployable", "bad": None}}
    assert ms._unscored_from_payload(payload) == {"lgbm_ranker": "model not deployable"}
    assert ms._unscored_from_payload({"scores": {}}) == {}
    assert ms._unscored_from_payload(None) == {}


# ---------------------------------------------------------------------------
# Gross cap: round-robin, never alphabetical starvation
# ---------------------------------------------------------------------------

def _plan(sid, n):
    p = SleevePlan(sid, 1000.0, float("nan"))
    p.orders = [PlannedOrder(sid, "buy", 1.0, False, False, 1.0, symbol=f"{sid[-1]}{i}")
                for i in range(n)]
    return p


def test_round_robin_cap_shares_room_across_sleeves():
    plans = [_plan("module/a", 3), _plan("module/b", 3), _plan("module/c", 3)]
    apply_gross_cap(plans, current_gross=0.0, cap=300.0, price=100.0, round_robin=True)
    assert [len(p.orders) for p in plans] == [1, 1, 1]
    assert all(p.orders[0].symbol.endswith("0") for p in plans)  # each sleeve's rank 1
    assert all(p.skip and "gross cap" in p.skip for p in plans)


def test_default_cap_order_is_unchanged_for_the_forward_test_sleeves():
    plans = [_plan("module/a", 3), _plan("module/b", 3)]
    apply_gross_cap(plans, current_gross=0.0, cap=300.0, price=100.0)
    assert [len(p.orders) for p in plans] == [3, 0]


def test_round_robin_cap_keeps_closing_orders_and_frees_room():
    a = _plan("module/a", 2)
    a.orders.insert(0, PlannedOrder("module/a", "sell", 1.0, False, True, 0.0, symbol="OLD"))
    b = _plan("module/b", 2)
    apply_gross_cap([a, b], current_gross=300.0, cap=300.0, price=100.0, round_robin=True)
    assert [o.symbol for o in a.orders] == ["OLD", "a0"]
    assert [o.symbol for o in b.orders] == []


# ---------------------------------------------------------------------------
# End to end on a real (file-backed) paper ledger
# ---------------------------------------------------------------------------

from tests.test_module_sleeves import (  # noqa: E402  (fixture + helpers reused)
    NOW,
    _FakeBroker,
    _Pacer,
    _macro,
    paper_env,  # noqa: F401  (pytest fixture)
)


def test_binary_module_sleeve_trades_end_to_end(paper_env, tmp_path):  # noqa: F811
    import asyncio
    import json

    quotes = {s: 20.0 for s in ("AAA", "BBB", "CCC", "DDD", "EEE", "FFF")}
    payload = {"scores": {
        # aroon-like: four names tie at +1, two at -1 (K=2 in paper_env).
        "aroon_trend": {"AAA": 1.0, "BBB": 1.0, "CCC": 1.0, "DDD": 1.0, "EEE": -1.0, "FFF": -1.0},
        "macro_regime": {s: 0.2 for s in quotes},
    }, "unscored": {"lgbm_ranker": "model not deployable"}}
    broker = _FakeBroker(quotes)
    report = asyncio.run(ms.run_module_sleeves(
        scores_payload=payload, macro_dto=_macro(), now=NOW, broker=broker,
        market_open=lambda _n: True, output_dir=tmp_path, pacer=_Pacer(),
        modules=["aroon_trend", "macro_regime", "lgbm_ranker"]))
    assert report.ran, report.reason
    held: Dict[str, set] = {}
    for p in broker.store.get_open_positions():
        held.setdefault(p.strategy_id, set()).add(p.symbol)
    expected = sorted(["AAA", "BBB", "CCC", "DDD"],
                      key=lambda s: ms._tiebreak(NOW.date(), "aroon_trend", s))[:2]
    assert held["module/aroon_trend"] == set(expected)
    assert "module/macro_regime" not in held and "module/lgbm_ranker" not in held
    rows = {s["strategy_id"]: s for s in report.sleeves}
    assert "4 names tied" in rows["module/aroon_trend"]["selection_note"]
    assert rows["module/macro_regime"]["skip"].startswith("market-level signal")
    assert rows["module/lgbm_ranker"]["skip"] == "no scores this cycle: model not deployable"
    frozen = json.loads(ms.targets_path(tmp_path).read_text())["selections"]
    assert frozen["module/aroon_trend"]["note"] == rows["module/aroon_trend"]["selection_note"]
    again = ms.read_frozen_selections(tmp_path, NOW.date())
    assert again["module/aroon_trend"].note == rows["module/aroon_trend"]["selection_note"]
