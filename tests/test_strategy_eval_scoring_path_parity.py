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

Phase 0 pinned every known divergence in ``EXPECTED_*_DIVERGENCES`` with the
reason it existed. Phases 1-2 (2026-11-17) fixed all of them, so both tables
are EMPTY: the two paths agree module by module (within ``spd.DELTA_TOL``) on
both fixtures. The exact-match machinery stays: a NEW divergence fails the
test with a per-module per-symbol diff. If one must be tolerated temporarily,
add an entry with a documented reason code (and delete it when the fix lands)
-- never skip or xfail instead.

Reason codes (A-D as in the scoring_path_mismatch_report; E-H found by this
harness or named in the report's later sections), each with the fix that
removed it (write-up: ``docs/known_issues/scoring_path_divergence_live_queue_2026_11.md``):

* **A** -- the vectorized builder filled a missing input with 0.0
  (``pipeline/production_steps.py`` ``vec_df`` ``.fillna(0.0)`` for MACD,
  Aroon Oscillator, RS vs SPY) and the module scored the 0.0 as a bearish
  reading (RS "underperforming -10", MACD "bearish crossover -15").
  FIXED in Phase 2.2: ``vec_df`` keeps NaN (the modules score an unmeasured
  input as 0) and the aggregator's core-input coverage floor holds a ticker
  with too few measured inputs at "HOLD (insufficient data)" (score 50).
* **A2** -- an upstream 0.0 for an unmeasurable indicator
  (``trend_indicators.py`` Aroon Oscillator = 0.0 under 22 bars -> "choppy
  -15") reached the pipeline. FIXED in Phase 2: ``trend_indicators.py``
  returns NaN under 22 bars.
* **B** -- the paths use different prices (dashboard Price vs last bar close).
  Not present in this fixture: :func:`test_price_source_agrees_on_production_shaped_data`
  pins that it is absent, so a regression of B shows up there.
* **C** -- the per-ticker row had no ``Symbol`` key (and the StrategyEvalStep
  fallback passed no context), so cross_sectional_momentum and multifactor
  scored 0 ("rank unavailable for ."). FIXED in Phase 1.1/1.2:
  ``evaluate_security`` sets ``Symbol``; advisory and the fallback pass the
  shared pre-computed context.
* **D** -- meta-label differences (latent: no deployable meta-labeler).
* **E** -- the advisory path computed technicals for one symbol without SPY,
  so relative_strength was always neutral on the live queue. FIXED in Phase
  1.3: advisory technicals are computed against the cycle's SPY bars.
* **F** -- (latent) advisory fed the RS-MACD slope into ``edge_garch`` as the
  Edge Ratio. FIXED in Phase 1.4, together with E.
* **G** -- the advisory path trimmed bars to the last 252 rows; ROC_12M
  needs 253, so timeseries_momentum scored 0 on the live queue for every
  symbol. FIXED in Phase 1 (4a): advisory keeps the pipeline's bars window
  (``pipeline.advisory_inputs.advisory_bars_lookback_days``).
* **H** -- with fewer bars than ``advisory.CONFIG["min_history_bars"]`` the
  advisory path passed ``trend_strength=50.0``, so aroon_trend's Aroon-Up
  fallback scored a fabricated "+10 Bullish". FIXED in Phase 1 (4b): NaN is
  passed and the module excludes itself.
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
    # Empty since scoring-parity Phases 1-2 (2026-11-17): strict parity.
}

#: StrategyEvalStep per-ticker fallback vs its own vectorized path (same
#: dashboard, so only the row builders and the context differ).
EXPECTED_FALLBACK_DIVERGENCES: Dict[Tuple[str, str], Tuple[str, FrozenSet[str]]] = {
    # Empty since scoring-parity Phases 1-2 (2026-11-17): strict parity.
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
    on both paths (no hidden contribution, no renormalization) -- except a
    ticker the core-input coverage floor held at "HOLD (insufficient data)",
    whose score is exactly the neutral 50 whatever its components add up to."""
    from signals.aggregator import INSUFFICIENT_DATA_SCORE

    for sym, e in _report(scenario)["symbols"].items():
        for side in ("pipeline", "advisory"):
            r = e[side]
            if r["insufficient_data"]:
                assert r["score"] == int(INSUFFICIENT_DATA_SCORE) == 50, (scenario, sym, side)
                assert r["signal"] == "HOLD", (scenario, sym, side)
                continue
            raw = 50.0
            for m in r["modules"].values():
                if m["contribution"] is not None:
                    raw += m["contribution"]
            assert r["score"] == int(round(max(0.0, min(100.0, raw)))), (scenario, sym, side, raw)


def test_coverage_floor_holds_the_short_history_symbol_on_both_paths():
    """MID has 20 bars with SPY missing: fewer than half its core technical
    inputs are measured, so BOTH paths hold it at "HOLD (insufficient data)"
    (score 50) instead of scoring fabricated or one-sided evidence. With SPY
    and full history (realistic) nothing is floored."""
    short = _report("spy_missing_short_history")["symbols"]
    floored = {(s, side) for s, e in short.items() for side in ("pipeline", "advisory")
               if e[side]["insufficient_data"]}
    assert floored == {("MID", "pipeline"), ("MID", "advisory")}
    for side in ("pipeline", "advisory"):
        assert short["MID"][side]["score"] == 50 and short["MID"][side]["signal"] == "HOLD"
    assert short["MID"]["advisory"]["action"] == "HOLD"
    realistic = _report("realistic")["symbols"]
    assert not any(e[side]["insufficient_data"] for e in realistic.values()
                   for side in ("pipeline", "advisory"))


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
# Divergence tables (empty since Phases 1-2: strict parity), matched exactly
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
            # Same tolerance as the tables (DELTA_TOL): the vectorized and
            # per-row module maths can differ in the last ulp (np.tanh vs
            # math.tanh), which is not a divergence.
            assert abs(_contrib(p, module) - _contrib(a, module)) <= spd.DELTA_TOL, (
                scenario, sym, module, _contrib(p, module), _contrib(a, module))


# ---------------------------------------------------------------------------
# Realized Edge Ratio (past closed trades): same value on every path
# ---------------------------------------------------------------------------

def _seeded_store(inputs):
    from tests.test_edge_ratio_scoring_inputs import _seed
    from transactions_store import TransactionsStore

    store = TransactionsStore(db_url="sqlite:///:memory:")
    _seed(store, "UPT", inputs.bars["UPT"], favourable=True)
    _seed(store, "DNT", inputs.bars["DNT"], favourable=False)
    return store


def test_seeded_ledger_advisory_matches_pipeline_module_by_module():
    """With a ledger that makes edge_garch's realized-edge half fire (UPT
    strong, DNT negative), the live queue and the paper pipeline still agree
    on every module for every symbol."""
    inputs = spd.build_fixture_inputs("realistic")
    report = spd.compute_paths(inputs, transactions_store=_seeded_store(inputs))
    pairs = {s: (e["pipeline"], e["advisory"]) for s, e in report["symbols"].items()}
    assert _diff_pairs(pairs) == {}, _diff_table(pairs)
    assert "Mathematical Edge" in report["symbols"]["UPT"]["pipeline"]["modules"]["edge_garch"]["explanation"]


def test_seeded_ledger_fallback_matches_vectorized(monkeypatch):
    """StrategyEvalStep's per-ticker fallback scores the same realized Edge
    Ratio as its vectorized path (edge_ratio_val vs vec_df['edge_ratio'])."""
    from signals import SignalAggregator

    inputs = spd.build_fixture_inputs("realistic")
    with spd.read_only_mode():
        vec = spd.run_pipeline_path(inputs, transactions_store=_seeded_store(inputs))

        def _raise(self, *a, **k):
            raise RuntimeError("force StrategyEvalStep's per-ticker fallback")

        with monkeypatch.context() as m:
            m.setattr(SignalAggregator, "aggregate_vectorized", _raise)
            tick = spd.run_pipeline_path(inputs, transactions_store=_seeded_store(inputs))
    pairs = {s: (vec[s], tick[s]) for s in inputs.symbols}
    assert {t["scoring_path"] for _v, t in pairs.values()} == {"per_ticker_fallback"}
    assert _diff_pairs(pairs) == {}, _diff_table(pairs)
    assert "Mathematical Edge" in tick["DNT"]["modules"]["edge_garch"]["explanation"]
