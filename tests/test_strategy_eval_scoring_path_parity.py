"""tests/test_strategy_eval_scoring_path_parity.py

Scoring-path parity harness (plan
``.claude/scoring_parity_and_input_defaults_implementation_plan.md``, Phase 0
item 5).

The platform scores each symbol through two input builders:

* **pipeline** -- ``StrategyEvalStep`` builds ``vec_df`` and calls
  ``SignalAggregator.aggregate_vectorized`` (drives ``main_pipeline`` paper
  trades); its per-ticker fallback calls ``evaluate_security`` row by row when
  the batch call raises;
* **live queue** -- ``engine/advisory.py::evaluate()`` calls
  ``StrategyEngine.evaluate_security`` per symbol (drives
  ``execution_queue.json``).

``tests/test_vectorized_signal_parity.py`` feeds both aggregator entry points
the SAME row and context, so it never sees the builders, which is where the
paths diverge. This file runs the REAL builders end to end
(``scripts/scoring_parity_diff.py``: TrendVolatilityStep -> ProcessingStep ->
StrategyEvalStep, and ``advisory.evaluate()`` with the real
``fetch_bars_for_universe``/``build_context_extras``) on production-shaped
offline data, with and without SPY and with one 20-bar symbol.

Phase 0 asserts only what holds today, and pins every known divergence in
``EXPECTED_*_DIVERGENCES`` with the reason it exists. The pinning is exact in
both directions: a NEW divergence fails the test, and so does a FIXED one (the
entry no longer matches). When a Phase 1/2 fix lands, delete its entries --
the goal is empty tables, i.e. strict per-module parity. Never skip or xfail
an entry instead.

Reason codes (A-D as in the scoring_path_mismatch_report; E-H found by this
harness or named in the report's later sections):

* **A** -- the vectorized builder fills a missing input with 0.0
  (``pipeline/production_steps.py`` ``vec_df`` ``.fillna(0.0)`` for MACD,
  Aroon Oscillator, RS vs SPY) and the module scores the 0.0 as a bearish
  reading (RS "underperforming -10", MACD "bearish crossover -15").
  Plan Phase 2.2.
* **A2** -- an upstream 0.0 for an unmeasurable indicator
  (``trend_indicators.py`` Aroon Oscillator = 0.0 under 22 bars -> "choppy
  -15") reaches the pipeline; the advisory path, with too little history to
  compute technicals at all, does not see it. Report section 2A "Related".
* **B** -- the paths use different prices (dashboard Price vs last bar close).
  Not present in this fixture: :func:`test_price_source_agrees_on_production_shaped_data`
  pins that it is absent, so a regression of B shows up there.
* **C** -- the per-ticker row has no ``Symbol`` key (and the StrategyEvalStep
  fallback passes no context), so cross_sectional_momentum and multifactor
  score 0 ("rank unavailable for ."). Plan Phase 1.1/1.2.
* **D** -- meta-label differences (latent: no deployable meta-labeler).
* **E** -- the advisory path computes technicals for one symbol without SPY,
  so relative_strength is always neutral on the live queue. Plan Phase 1.3.
* **F** -- (latent, not observable yet) advisory feeds the RS-MACD slope into
  ``edge_garch`` as the Edge Ratio (plan Phase 1.4). RS-MACD is NaN without
  SPY (E), so the mis-wire scores nothing today; it turns on the moment E is
  fixed, so Phases 1.3 and 1.4 must land together.
* **G** -- the advisory path trims bars to the last 252 rows
  (``advisory.py`` Step 1); ROC_12M needs 253, so
  ``processing_engine.calculate_technical_metrics`` fills it with 0.0 and
  timeseries_momentum scores 0 ("Bullish (ROC_12M=0.0%)") on the live queue
  for EVERY symbol. Not in the plan yet -- found by this harness.
* **H** -- with fewer bars than ``advisory.CONFIG["min_history_bars"]`` the
  advisory path has no technicals and passes ``trend_strength=50.0``
  (``advisory.py`` Step 8 ``or 50.0``); aroon_trend's Aroon-Up fallback then
  scores a fabricated "+10 Bullish (Aroon >= 50)". Found by this harness.
"""
from __future__ import annotations

import math
from typing import Dict, FrozenSet, Set, Tuple

import pytest

from scripts import scoring_parity_diff as spd

ALL = frozenset(spd.FIXTURE_SYMBOLS)

REASON_CODES = {
    "A": "vectorized builder fills a missing input with 0.0 (scored as bearish)",
    "A2": "upstream 0.0 for an unmeasurable indicator (Aroon Osc under 22 bars)",
    "B": "different price sources",
    "C": "per-ticker row has no Symbol / no pre-computed context",
    "D": "meta-label path differences (latent)",
    "E": "advisory technicals computed without SPY",
    "F": "advisory RS-MACD fed to edge_garch as Edge Ratio (latent until E is fixed)",
    "G": "advisory 252-bar window: ROC_12M filled 0.0, timeseries_momentum always 0",
    "H": "advisory trend_strength=50.0 default when it has no technicals",
}

#: (scenario, module) -> (reason codes, symbols whose contribution differs)
#: advisory (live queue) vs StrategyEvalStep vectorized (paper pipeline).
EXPECTED_ADVISORY_DIVERGENCES: Dict[Tuple[str, str], Tuple[str, FrozenSet[str]]] = {
    ("realistic", "cross_sectional_momentum"): ("C", ALL),
    ("realistic", "multifactor"): ("C", ALL),
    ("realistic", "relative_strength"): ("E", ALL),
    ("realistic", "timeseries_momentum"): ("G", ALL),
    # FLT's xsec rank is the median (score 0 on both paths); MID has no rank.
    ("spy_missing_short_history", "cross_sectional_momentum"): ("C", frozenset({"UPT", "DNT", "UP2"})),
    ("spy_missing_short_history", "multifactor"): ("C", frozenset({"UPT", "DNT", "FLT", "UP2"})),
    ("spy_missing_short_history", "relative_strength"): ("A+E", ALL),
    ("spy_missing_short_history", "timeseries_momentum"): ("G", frozenset({"UPT", "DNT", "FLT", "UP2"})),
    ("spy_missing_short_history", "aroon_trend"): ("A2+H", frozenset({"MID"})),
    ("spy_missing_short_history", "macd_momentum"): ("A", frozenset({"MID"})),
}

#: StrategyEvalStep per-ticker fallback vs its own vectorized path (same
#: dashboard, so only the row builders and the context differ).
EXPECTED_FALLBACK_DIVERGENCES: Dict[Tuple[str, str], Tuple[str, FrozenSet[str]]] = {
    ("realistic", "cross_sectional_momentum"): ("C", ALL),
    ("realistic", "multifactor"): ("C", ALL),
    ("spy_missing_short_history", "cross_sectional_momentum"): ("C", frozenset({"UPT", "DNT", "UP2"})),
    ("spy_missing_short_history", "multifactor"): ("C", frozenset({"UPT", "DNT", "FLT", "UP2"})),
    ("spy_missing_short_history", "relative_strength"): ("A", ALL),
    ("spy_missing_short_history", "macd_momentum"): ("A", frozenset({"MID"})),
}

_CACHE: Dict[str, dict] = {}


def _report(scenario: str) -> dict:
    """compute_paths on the fixture, computed once per scenario per worker
    (inside a test, so the root conftest's per-test store isolation applies)."""
    if scenario not in _CACHE:
        _CACHE[scenario] = spd.compute_paths(spd.build_fixture_inputs(scenario))
    return _CACHE[scenario]


def _fallback_vs_vectorized(scenario: str, monkeypatch) -> Dict[str, Tuple[dict, dict]]:
    key = f"fallback:{scenario}"
    if key not in _CACHE:
        from signals import SignalAggregator
        from transactions_store import TransactionsStore

        inputs = spd.build_fixture_inputs(scenario)
        with spd.read_only_mode():
            vec = spd.run_pipeline_path(inputs, transactions_store=TransactionsStore(db_url="sqlite:///:memory:"))

            def _raise(self, *a, **k):
                raise RuntimeError("force StrategyEvalStep's per-ticker fallback")

            with monkeypatch.context() as m:
                m.setattr(SignalAggregator, "aggregate_vectorized", _raise)
                tick = spd.run_pipeline_path(inputs, transactions_store=TransactionsStore(db_url="sqlite:///:memory:"))
        _CACHE[key] = {s: (vec[s], tick[s]) for s in inputs.symbols}
    return _CACHE[key]


def _contrib(side: dict, module: str) -> float:
    c = (side["modules"].get(module) or {}).get("contribution")
    return 0.0 if c is None else float(c)


def _diff_pairs(pairs: Dict[str, Tuple[dict, dict]]) -> Dict[str, Set[str]]:
    """module -> symbols whose contribution differs (second minus first)."""
    out: Dict[str, Set[str]] = {}
    for sym, (a, b) in pairs.items():
        for module in set(a["modules"]) | set(b["modules"]):
            if abs(_contrib(b, module) - _contrib(a, module)) > spd.DELTA_TOL:
                out.setdefault(module, set()).add(sym)
    return out


def _diff_table(pairs: Dict[str, Tuple[dict, dict]]) -> str:
    lines = []
    for sym, (a, b) in pairs.items():
        for module in sorted(set(a["modules"]) | set(b["modules"])):
            d = _contrib(b, module) - _contrib(a, module)
            if abs(d) > spd.DELTA_TOL:
                lines.append(
                    f"  {sym:<4} {module:<26} {d:+7.2f}  first: {(a['modules'].get(module) or {}).get('explanation', '')[:60]!r}"
                    f"  second: {(b['modules'].get(module) or {}).get('explanation', '')[:60]!r}"
                )
    return "\n".join(lines)


def _assert_matches_table(scenario, observed: Dict[str, Set[str]], table, table_name, detail):
    expected = {m: set(syms) for (sc, m), (_r, syms) in table.items() if sc == scenario}
    new = {m: sorted(s - expected.get(m, set())) for m, s in observed.items() if s - expected.get(m, set())}
    fixed = {m: sorted(s - observed.get(m, set())) for m, s in expected.items() if s - observed.get(m, set())}
    assert not new and not fixed, (
        f"{table_name}[{scenario}] is out of date.\n"
        f"  NEW divergences (add an entry with a reason code, or fix the cause): {new}\n"
        f"  divergences that no longer exist (a fix landed -- delete these entries): {fixed}\n"
        f"Per-module per-symbol diff (points):\n{detail}"
    )


# ---------------------------------------------------------------------------
# Invariants that hold today
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("scenario", spd.FIXTURE_SCENARIOS)
def test_both_paths_score_every_symbol_with_a_finite_score(scenario):
    for sym, e in _report(scenario)["symbols"].items():
        for side in ("pipeline", "advisory"):
            r = e[side]
            assert r.get("scored"), (scenario, sym, side, r)
            assert isinstance(r["score"], int) and 0 <= r["score"] <= 100
            assert r["signal"] in {"STRONG BUY", "BUY", "HOLD", "RISK REDUCE"}
            for name, m in r["modules"].items():
                c = m["contribution"]
                assert c is None or math.isfinite(c), (scenario, sym, side, name, c)


@pytest.mark.parametrize("scenario", spd.FIXTURE_SCENARIOS)
def test_pipeline_scores_through_the_vectorized_path(scenario):
    assert {e["pipeline"]["scoring_path"] for e in _report(scenario)["symbols"].values()} == {"vectorized"}


@pytest.mark.parametrize("scenario", spd.FIXTURE_SCENARIOS)
def test_score_equals_neutral_base_plus_components_on_both_paths(scenario):
    """Aggregator arithmetic: Score == round(clamp(50 + sum(Score_Components)))
    on both paths (no hidden contribution, no renormalization)."""
    for sym, e in _report(scenario)["symbols"].items():
        for side in ("pipeline", "advisory"):
            r = e[side]
            raw = 50.0
            for m in r["modules"].values():
                if m["contribution"] is not None:
                    raw += m["contribution"]
            assert r["score"] == int(round(max(0.0, min(100.0, raw)))), (scenario, sym, side, raw)


@pytest.mark.parametrize("scenario", spd.FIXTURE_SCENARIOS)
def test_price_source_agrees_on_production_shaped_data(scenario):
    """Cause B is absent when the quote equals the last close (as here); the
    paths then price every symbol identically."""
    for sym, e in _report(scenario)["symbols"].items():
        assert e["pipeline"]["price"] == e["advisory"]["price"], sym


@pytest.mark.parametrize("scenario", spd.FIXTURE_SCENARIOS)
def test_meta_label_composite_inputs_are_neutral_on_both_paths(scenario):
    """D is latent: no meta-labeler is deployable, so neither path's sizing
    composite moves (pinned so a promoted labeler shows up here)."""
    report = _report(scenario)
    assert report["symbols"]  # non-empty
    from ml.meta_labeling import global_meta_registry

    assert not getattr(global_meta_registry, "_labelers", {})


# ---------------------------------------------------------------------------
# Known divergences, pinned exactly
# ---------------------------------------------------------------------------

def test_expected_divergence_tables_only_use_documented_reason_codes():
    for table in (EXPECTED_ADVISORY_DIVERGENCES, EXPECTED_FALLBACK_DIVERGENCES):
        for key, (codes, syms) in table.items():
            assert key[0] in spd.FIXTURE_SCENARIOS and syms
            assert all(c in REASON_CODES for c in codes.split("+")), key


@pytest.mark.parametrize("scenario", spd.FIXTURE_SCENARIOS)
def test_advisory_vs_pipeline_divergences_match_the_expected_table(scenario):
    report = _report(scenario)
    pairs = {s: (e["pipeline"], e["advisory"]) for s, e in report["symbols"].items()}
    _assert_matches_table(scenario, _diff_pairs(pairs), EXPECTED_ADVISORY_DIVERGENCES,
                          "EXPECTED_ADVISORY_DIVERGENCES", _diff_table(pairs))
    # The tool's own module_deltas agree with this harness's view.
    tool_view: Dict[str, Set[str]] = {}
    for s, e in report["symbols"].items():
        for m in e["module_deltas"]:
            tool_view.setdefault(m, set()).add(s)
    assert tool_view == _diff_pairs(pairs)


@pytest.mark.parametrize("scenario", spd.FIXTURE_SCENARIOS)
def test_strategy_eval_fallback_vs_vectorized_divergences_match_the_expected_table(scenario, monkeypatch):
    pairs = _fallback_vs_vectorized(scenario, monkeypatch)
    assert {v["scoring_path"] for v, _t in pairs.values()} == {"vectorized"}
    assert {t["scoring_path"] for _v, t in pairs.values()} == {"per_ticker_fallback"}
    _assert_matches_table(scenario, _diff_pairs(pairs), EXPECTED_FALLBACK_DIVERGENCES,
                          "EXPECTED_FALLBACK_DIVERGENCES", _diff_table(pairs))


@pytest.mark.parametrize("scenario", spd.FIXTURE_SCENARIOS)
def test_modules_outside_the_tables_agree_exactly(scenario):
    """Every module not listed for a scenario contributes the same points on
    both paths for every symbol (the strict-parity set that grows as entries
    are deleted)."""
    report = _report(scenario)
    listed = {m for (sc, m) in EXPECTED_ADVISORY_DIVERGENCES if sc == scenario}
    for sym, e in report["symbols"].items():
        p, a = e["pipeline"], e["advisory"]
        for module in (set(p["modules"]) | set(a["modules"])) - listed:
            assert _contrib(p, module) == _contrib(a, module), (scenario, sym, module)
