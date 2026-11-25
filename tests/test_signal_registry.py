"""
InvestYo Quant Platform - Signal Registry Unit Tests
===================================================
Tests registration, retrieval, and execution in SignalRegistry.
"""

import pytest  # type: ignore
import pandas as pd
from signals.base import SignalModule, SignalContext, SignalOutput
from signals.registry import SignalRegistry
from dto_models import MarketBarDTO, FundamentalDataDTO, MacroEconomicDTO
from datetime import datetime


class MockFeatureSignal(SignalModule):
    name = "mock_feature"
    required_features = ["test_feature_1", "test_feature_2"]

    def compute(self, row: pd.Series, context: SignalContext) -> SignalOutput:
        val1 = row["test_feature_1"]
        val2 = row["test_feature_2"]
        score = (val1 + val2) / 2.0
        return SignalOutput(score=score, confidence=0.8, explanation="Mock computed")


def test_signal_registry_roundtrip():
    registry = SignalRegistry()
    module = MockFeatureSignal()
    
    # 1. Register
    registry.register(module)
    
    # 2. Get and check name
    retrieved = registry.get("mock_feature")
    assert retrieved == module
    assert retrieved.name == "mock_feature"
    assert "mock_feature" in registry.get_all()

    # 3. Compute with valid features
    row = pd.Series({"test_feature_1": 0.5, "test_feature_2": -0.1})
    bar = MarketBarDTO(datetime.now(), "MOCK", 10.0, 10.0, 10.0, 10.0, 100)
    fundamentals = FundamentalDataDTO(
        ticker="MOCK", company_name="Mock Corp", sector="Technology",
        pe_ratio=15.0, pb_ratio=1.5, book_value=100.0, eps_trailing=5.0,
        dividend_yield=0.02, dividend_growth_rate=0.05, payout_ratio=0.30
    )
    macro = MacroEconomicDTO(0.1, 2.0, 1.0, 4.0)
    context = SignalContext(bar=bar, fundamentals=fundamentals, macro=macro)
    
    outputs = registry.compute_all(row, context)
    assert "mock_feature" in outputs
    assert outputs["mock_feature"].score == 0.2
    assert outputs["mock_feature"].confidence == 0.8
    assert outputs["mock_feature"].explanation == "Mock computed"


def test_signal_registry_missing_features():
    """Graduated-degrade convention (CLAUDE.md): a module whose
    required_features aren't present in this cycle's row is skipped (absent
    from outputs, logged at WARNING) rather than raising and aborting every
    other module's computation."""
    registry = SignalRegistry()
    module = MockFeatureSignal()
    registry.register(module)

    # Missing test_feature_2
    row = pd.Series({"test_feature_1": 0.5})
    bar = MarketBarDTO(datetime.now(), "MOCK", 10.0, 10.0, 10.0, 10.0, 100)
    fundamentals = FundamentalDataDTO(
        ticker="MOCK", company_name="Mock Corp", sector="Technology",
        pe_ratio=15.0, pb_ratio=1.5, book_value=100.0, eps_trailing=5.0,
        dividend_yield=0.02, dividend_growth_rate=0.05, payout_ratio=0.30
    )
    macro = MacroEconomicDTO(0.1, 2.0, 1.0, 4.0)
    context = SignalContext(bar=bar, fundamentals=fundamentals, macro=macro)

    outputs = registry.compute_all(row, context)
    assert "mock_feature" not in outputs
    assert outputs == {}


class OtherFeatureSignal(SignalModule):
    name = "other_feature"
    required_features = ["other_feature_1"]

    def compute(self, row: pd.Series, context: SignalContext) -> SignalOutput:
        return SignalOutput(score=row["other_feature_1"], confidence=0.9, explanation="Other computed")


def test_signal_registry_missing_features_skip_is_per_module_not_global():
    """Two registered modules, only one has all required features present in
    this cycle's row -- the fully-satisfied module's output must still be
    present and correct; the incomplete module is skipped alone, proving the
    skip does not abort the whole registry's computation."""
    registry = SignalRegistry()
    mock_module = MockFeatureSignal()
    other_module = OtherFeatureSignal()
    registry.register(mock_module)
    registry.register(other_module)

    # test_feature_2 is missing (mock_feature incomplete); other_feature_1 is present.
    row = pd.Series({"test_feature_1": 0.5, "other_feature_1": 1.25})
    bar = MarketBarDTO(datetime.now(), "MOCK", 10.0, 10.0, 10.0, 10.0, 100)
    fundamentals = FundamentalDataDTO(
        ticker="MOCK", company_name="Mock Corp", sector="Technology",
        pe_ratio=15.0, pb_ratio=1.5, book_value=100.0, eps_trailing=5.0,
        dividend_yield=0.02, dividend_growth_rate=0.05, payout_ratio=0.30
    )
    macro = MacroEconomicDTO(0.1, 2.0, 1.0, 4.0)
    context = SignalContext(bar=bar, fundamentals=fundamentals, macro=macro)

    outputs = registry.compute_all(row, context)
    assert "mock_feature" not in outputs
    assert "other_feature" in outputs
    assert outputs["other_feature"].score == 1.25
    assert outputs["other_feature"].confidence == 0.9


def test_signal_registry_invalid_registration():
    registry = SignalRegistry()

    class BadSignal(SignalModule):
        name = ""  # Invalid name
        required_features = []
        def compute(self, row, context):
            return SignalOutput(0.0, 0.0, "")

    with pytest.raises(ValueError, match="Signal module must have a non-empty 'name'"):
        registry.register(BadSignal())


# ============================================================================
# Finding 13 -- registration collision guard
# ============================================================================

class _DuplicateNameSignalA(SignalModule):
    name = "duplicate_name"
    required_features: list = []

    def compute(self, row, context):
        return SignalOutput(0.1, 0.5, "A")


class _DuplicateNameSignalB(SignalModule):
    """A DIFFERENT class that happens to share the same ``name`` as
    ``_DuplicateNameSignalA`` -- the realistic collision scenario (e.g. a
    copy-pasted module that forgot to rename itself)."""

    name = "duplicate_name"
    required_features: list = []

    def compute(self, row, context):
        return SignalOutput(-0.9, 0.9, "B")


def test_double_registration_with_different_instance_raises():
    """A second, DIFFERENT module instance registered under a name already
    in use must raise -- previously this silently overwrote the first
    registration with no signal to the caller, violating this codebase's
    'never silently drop, skip, or double-register a module' convention."""
    registry = SignalRegistry()
    registry.register(_DuplicateNameSignalA())

    with pytest.raises(ValueError, match="collision"):
        registry.register(_DuplicateNameSignalB())

    # The FIRST registration must survive untouched -- not silently
    # replaced by the (rejected) second registration attempt.
    retrieved = registry.get("duplicate_name")
    assert isinstance(retrieved, _DuplicateNameSignalA)


def test_registering_the_same_instance_twice_is_a_harmless_noop():
    """Re-registering the EXACT SAME object (e.g. via two import paths that
    resolve to the same singleton) is not a real collision and must not
    raise -- it's the same module, not two modules fighting over one name."""
    registry = SignalRegistry()
    module = _DuplicateNameSignalA()
    registry.register(module)
    registry.register(module)  # must not raise
    assert registry.get("duplicate_name") is module


def test_all_real_signal_modules_register_without_collision():
    """Exercises the FULL real signal-loading path (signals/__init__.py's
    _register_all(), which every one of the platform's registered
    SignalModule implementations goes through at import time) rather than a
    synthetic registry -- proving the collision check doesn't false-positive
    against the platform's own real module set."""
    import signals  # noqa: F401 -- triggers signals/__init__.py::_register_all()
    from signals.registry import global_registry as real_global_registry

    all_modules = real_global_registry.get_all()
    # Matches docs/signals/README.md's documented count of registered
    # SignalModule implementations; a regression here (fewer than expected)
    # would indicate a module silently failed to register.
    assert len(all_modules) >= 17
    # Every registered name is unique by construction (a dict can't hold
    # duplicate keys) -- the real assertion is that registration itself
    # never raised while loading the full real module set above.
    assert len(all_modules) == len(set(all_modules.keys()))


class _PreComputeRecorder(SignalModule):
    required_features = []

    def __init__(self, name, calls):
        self.name = name
        self._calls = calls

    def compute(self, row, context):
        return SignalOutput(score=0.0, confidence=0.0, explanation="")

    def pre_compute(self, universe_df, context):
        self._calls.append(self.name)


def test_run_pre_compute_skips_operator_disabled_modules(monkeypatch):
    from settings import settings

    calls = []
    registry = SignalRegistry()
    for n in ("alpha", "beta", "gamma"):
        registry.register(_PreComputeRecorder(n, calls))
    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", ["beta"])
    registry.run_pre_compute(pd.DataFrame({"Symbol": ["X"]}), None)
    assert calls == ["alpha", "gamma"]
    assert registry.last_pre_compute_skipped == frozenset({"beta"})
    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [])
    registry.run_pre_compute(pd.DataFrame({"Symbol": ["X"]}), None)
    assert registry.last_pre_compute_skipped == frozenset()


def test_run_pre_compute_runs_all_when_none_disabled(monkeypatch):
    from settings import settings

    calls = []
    registry = SignalRegistry()
    for n in ("alpha", "beta"):
        registry.register(_PreComputeRecorder(n, calls))
    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [])
    registry.run_pre_compute(pd.DataFrame({"Symbol": ["X"]}), None)
    assert calls == ["alpha", "beta"]


def test_run_pre_compute_fails_open_when_settings_unreadable(monkeypatch):
    import signals.registry as reg_mod

    class _Broken:
        @property
        def DISABLED_SIGNAL_MODULES(self):
            raise RuntimeError("settings broken")

    import settings as settings_pkg

    calls = []
    registry = SignalRegistry()
    for n in ("alpha", "beta"):
        registry.register(_PreComputeRecorder(n, calls))
    monkeypatch.setattr(settings_pkg, "settings", _Broken())
    assert reg_mod._operator_disabled_modules() == frozenset()
    registry.run_pre_compute(pd.DataFrame({"Symbol": ["X"]}), None)
    assert calls == ["alpha", "beta"]


# ---------------------------------------------------------------------------
# Per-module isolation (backlog B1 / signals sweep P1,
# docs/known_issues/signal_registry_module_exception_aborts_cycle_2026_11.md):
# one module raising in pre_compute / compute / compute_vectorized must not
# abort the other modules, and its own output must be absent (never 0.0).
# ---------------------------------------------------------------------------


def _iso_context():
    bar = MarketBarDTO(datetime(2026, 11, 25), "MOCK", 10.0, 10.0, 10.0, 10.0, 100)
    return SignalContext(
        bar=bar,
        fundamentals=FundamentalDataDTO.unavailable("MOCK"),
        macro=MacroEconomicDTO(0.1, 2.0, 1.0, 4.0),
    )


class _RankWriter(SignalModule):
    """Cross-sectional fake: pre_compute fills xsec_percentile_ranks, compute
    reads its ticker's rank (score = 2*rank - 1)."""

    name = "rank_writer"
    required_features = ["f"]

    def pre_compute(self, universe_df, context):
        for i, sym in enumerate(universe_df["Symbol"]):
            context.xsec_percentile_ranks[sym] = (i + 1) / (len(universe_df) + 1)

    def compute(self, row, context):
        rank = context.xsec_percentile_ranks.get(row["Symbol"])
        return SignalOutput(score=2.0 * rank - 1.0, confidence=1.0, explanation="rank")


class _PlainA(SignalModule):
    name = "plain_a"
    required_features = ["f"]

    def compute(self, row, context):
        return SignalOutput(score=float(row["f"]) * 0.37, confidence=1.0, explanation="a")


class _PlainB(SignalModule):
    name = "plain_b"
    required_features = ["f"]

    def compute(self, row, context):
        return SignalOutput(score=-float(row["f"]) * 0.11 + 0.05, confidence=1.0, explanation="b")


class _RaisesInPreCompute(SignalModule):
    """Writes PART of a context field, then raises (the half-written dict must
    not survive), and its compute() would emit a fabricated 0.0."""

    name = "raises_pre"
    required_features = ["f"]

    def pre_compute(self, universe_df, context):
        context.multifactor_scores["PARTIAL"] = {"Multifactor_Composite": 0.0}
        raise ValueError("boom in pre_compute")

    def compute(self, row, context):
        return SignalOutput(score=0.0, confidence=0.0, explanation="placeholder")


class _RaisesInCompute(SignalModule):
    name = "raises_compute"
    required_features = ["f"]

    def compute(self, row, context):
        raise RuntimeError("boom in compute")


class _RaisesInVectorized(SignalModule):
    name = "raises_vectorized"
    required_features = ["f"]

    def compute(self, row, context):
        return SignalOutput(score=0.5, confidence=1.0, explanation="row path ok")

    def compute_vectorized(self, df, context):
        raise RuntimeError("boom in compute_vectorized")


def _iso_universe():
    return pd.DataFrame(
        {"Symbol": ["AAA", "BBB", "CCC"], "f": [0.3, -0.7, 1.1]},
        index=["AAA", "BBB", "CCC"],
    )


def _iso_registry(*extra, before=True):
    """Healthy modules with the failing one(s) registered FIRST (before=True)
    so a non-isolated loop would never reach the healthy ones."""
    registry = SignalRegistry()
    healthy = [_RankWriter(), _PlainA(), _PlainB()]
    for m in (list(extra) + healthy) if before else (healthy + list(extra)):
        registry.register(m)
    return registry


_ISO_WEIGHTS = {"rank_writer": 7.0, "plain_a": 11.0, "plain_b": 5.0,
                "raises_pre": 9.0, "raises_compute": 9.0, "raises_vectorized": 9.0}


def test_pre_compute_exception_is_isolated_and_context_left_absent(monkeypatch, caplog):
    from settings import settings

    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [])
    registry = _iso_registry(_RaisesInPreCompute())
    ctx = _iso_context()
    with caplog.at_level("WARNING", logger="signals.registry"):
        registry.run_pre_compute(_iso_universe(), ctx)  # must not raise

    # The later cross-sectional module still ran.
    assert set(ctx.xsec_percentile_ranks) == {"AAA", "BBB", "CCC"}
    # The failing module's half-written field was rolled back to empty.
    assert ctx.multifactor_scores == {}
    assert registry.last_pre_compute_failed == frozenset({"raises_pre"})
    # Its outputs are placeholders this cycle: the score panel must skip it.
    assert "raises_pre" in registry.last_pre_compute_skipped
    assert any("raises_pre" in r.getMessage() and "boom in pre_compute" in r.getMessage()
               for r in caplog.records if r.levelname == "WARNING")

    # Absent (not 0.0) from both compute paths; the others are present.
    row = _iso_universe().loc["AAA"]
    outs = registry.compute_all(row, ctx)
    assert "raises_pre" not in outs
    assert set(outs) == {"rank_writer", "plain_a", "plain_b"}
    vec = registry.compute_all_vectorized(_iso_universe(), ctx)
    assert "raises_pre" not in vec
    assert set(vec) == {"rank_writer", "plain_a", "plain_b"}


def test_pre_compute_failure_resets_on_next_clean_run(monkeypatch):
    from settings import settings

    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [])
    failing = _RaisesInPreCompute()
    registry = _iso_registry(failing)
    registry.run_pre_compute(_iso_universe(), _iso_context())
    assert registry.last_pre_compute_failed == frozenset({"raises_pre"})

    monkeypatch.setattr(failing, "pre_compute", lambda universe_df, context: None)
    ctx = _iso_context()
    registry.run_pre_compute(_iso_universe(), ctx)
    assert registry.last_pre_compute_failed == frozenset()
    assert registry.last_pre_compute_skipped == frozenset()
    assert "raises_pre" in registry.compute_all(_iso_universe().loc["AAA"], ctx)


def test_compute_exception_is_isolated_and_output_absent(caplog):
    registry = _iso_registry(_RaisesInCompute())
    ctx = _iso_context()
    registry.run_pre_compute(_iso_universe(), ctx)
    with caplog.at_level("WARNING", logger="signals.registry"):
        outs = registry.compute_all(_iso_universe().loc["BBB"], ctx)
    assert "raises_compute" not in outs
    assert set(outs) == {"rank_writer", "plain_a", "plain_b"}
    assert any("raises_compute" in r.getMessage() and "boom in compute" in r.getMessage()
               for r in caplog.records if r.levelname == "WARNING")

    # The default compute_vectorized calls compute() row by row: same isolation.
    vec = registry.compute_all_vectorized(_iso_universe(), ctx)
    assert "raises_compute" not in vec
    assert set(vec) == {"rank_writer", "plain_a", "plain_b"}


def test_compute_vectorized_exception_is_isolated_and_output_absent(caplog):
    registry = _iso_registry(_RaisesInVectorized())
    ctx = _iso_context()
    registry.run_pre_compute(_iso_universe(), ctx)
    with caplog.at_level("WARNING", logger="signals.registry"):
        vec = registry.compute_all_vectorized(_iso_universe(), ctx)
    assert "raises_vectorized" not in vec
    assert set(vec) == {"rank_writer", "plain_a", "plain_b"}
    assert any("raises_vectorized" in r.getMessage() for r in caplog.records
               if r.levelname == "WARNING")


@pytest.mark.parametrize("failing_cls", [_RaisesInPreCompute, _RaisesInCompute, _RaisesInVectorized])
@pytest.mark.parametrize("before", [True, False])
def test_survivor_scores_bit_identical_to_run_without_failing_module(monkeypatch, failing_cls, before):
    """The aggregate score with a failing module isolated equals, bit for bit,
    the score of a registry that never had that module (row and vectorized)."""
    from settings import settings
    from signals.aggregator import SignalAggregator

    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [])

    def _scores(registry):
        ctx = _iso_context()
        registry.run_pre_compute(_iso_universe(), ctx)
        agg = SignalAggregator(registry, weights=dict(_ISO_WEIGHTS))
        row_scores = {t: agg.aggregate(_iso_universe().loc[t], ctx)[0] for t in _iso_universe().index}
        vec = agg.aggregate_vectorized(_iso_universe(), ctx)
        vec_scores = {t: vec[t][0] for t in _iso_universe().index}
        vec_outputs = {t: {n: o.score for n, o in vec[t][4].items()} for t in _iso_universe().index}
        return row_scores, vec_scores, vec_outputs

    baseline = _scores(_iso_registry())
    with_failing = _scores(_iso_registry(failing_cls(), before=before))
    if failing_cls is not _RaisesInVectorized:
        # (_RaisesInVectorized's row-wise compute() works, so the row path
        # rightly includes it; only its vectorized batch is isolated.)
        assert with_failing[0] == baseline[0]
    assert with_failing[1] == baseline[1]
    assert with_failing[2] == baseline[2]
    for t in _iso_universe().index:
        assert failing_cls.name not in with_failing[2][t]
