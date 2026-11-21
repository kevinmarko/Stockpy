"""
InvestYo Quant Platform - Sector-Neutral Earnings-Quality Rank (SNEQR) Tests
==============================================================================
Unit tests for signals/sector_quality_rank.py: within-sector z-scoring,
thin-sector exclusion, missing-data handling (no fabrication), the [-1, +1]
score mapping, and no-lookahead / determinism guarantees.
"""

from __future__ import annotations

import math
from datetime import datetime

import numpy as np
import pandas as pd
import pytest

from signals.sector_quality_rank import (
    SectorNeutralQualitySignal,
    SYMBOL_COL,
    SECTOR_COL,
    ACCRUAL_RATIO_COL,
    GROSS_PROFITABILITY_COL,
    MIN_SECTOR_SIZE,
    SMALL_SECTOR_POOL_LABEL,
    sector_peer_groups,
)
from signals.base import SignalContext, SignalModule
from dto_models import MarketBarDTO, FundamentalDataDTO, MacroEconomicDTO


# =============================================================================
# Fixtures
# =============================================================================

def _make_context() -> SignalContext:
    bar = MarketBarDTO(datetime.now(), "TEST", 100.0, 100.0, 100.0, 100.0, 1000)
    fund = FundamentalDataDTO(
        ticker="TEST", pe_ratio=None, pb_ratio=None, dividend_yield=0.0,
        book_value=0.0, eps_trailing=0.0, dividend_growth_rate=0.0,
        payout_ratio=0.0, sector="Unknown", company_name="Unknown",
    )
    macro = MacroEconomicDTO(
        yield_curve_10y_2y=0.5, high_yield_oas=2.0, inflation_rate=0.03,
        vix_value=15.0,
    )
    return SignalContext(bar=bar, fundamentals=fund, macro=macro)


def _synthetic_universe(seed: int = 11) -> pd.DataFrame:
    """Two sectors of 10 names each. Within each sector, GOOD* names are
    engineered with high accrual quality (low/negative accruals, sign-flipped
    so higher = better) and high gross profitability; AVG* names are
    engineered worse on both axes. Tech sector's raw scale is deliberately
    shifted higher than Financials' so a naive market-wide (non-sector-
    neutral) ranking would systematically favor Tech -- this is exactly the
    property sector-neutral ranking must correct for.
    """
    rng = np.random.RandomState(seed)
    rows = []

    # Financials: lower raw scale for both inputs.
    for i in range(5):
        rows.append({
            "Symbol": f"FIN_GOOD{i}", "sector": "Financials",
            ACCRUAL_RATIO_COL: rng.uniform(0.05, 0.10),
            GROSS_PROFITABILITY_COL: rng.uniform(0.05, 0.10),
        })
    for i in range(5):
        rows.append({
            "Symbol": f"FIN_AVG{i}", "sector": "Financials",
            ACCRUAL_RATIO_COL: rng.uniform(-0.10, -0.05),
            GROSS_PROFITABILITY_COL: rng.uniform(-0.10, -0.05),
        })

    # Technology: higher raw scale for both inputs (structurally "better"
    # looking on an absolute basis, but sector-neutral ranking must not let
    # this systematically dominate Financials).
    for i in range(5):
        rows.append({
            "Symbol": f"TECH_GOOD{i}", "sector": "Technology",
            ACCRUAL_RATIO_COL: rng.uniform(0.45, 0.50),
            GROSS_PROFITABILITY_COL: rng.uniform(0.45, 0.50),
        })
    for i in range(5):
        rows.append({
            "Symbol": f"TECH_AVG{i}", "sector": "Technology",
            ACCRUAL_RATIO_COL: rng.uniform(0.30, 0.35),
            GROSS_PROFITABILITY_COL: rng.uniform(0.30, 0.35),
        })

    return pd.DataFrame(rows)


# =============================================================================
# Happy path: within-sector ranking recovers engineered top names in BOTH sectors
# =============================================================================
def test_top_ranked_names_recovered_within_each_sector():
    df = _synthetic_universe()
    ctx = _make_context()
    module = SectorNeutralQualitySignal()
    module.pre_compute(df, ctx)

    # Every FIN_GOOD* must outrank every FIN_AVG* WITHIN Financials.
    for i in range(5):
        assert ctx.sector_quality_ranks[f"FIN_GOOD{i}"] > ctx.sector_quality_ranks[f"FIN_AVG{i}"]

    # Every TECH_GOOD* must outrank every TECH_AVG* WITHIN Technology.
    for i in range(5):
        assert ctx.sector_quality_ranks[f"TECH_GOOD{i}"] > ctx.sector_quality_ranks[f"TECH_AVG{i}"]


def test_sector_neutrality_best_financial_scores_as_well_as_best_tech():
    """The best Financials name and the best Technology name must land in the
    same (top) percentile band WITHIN their own sector, despite Technology's
    raw inputs being on a structurally higher absolute scale. A non-sector-
    neutral (market-wide) ranking would instead always favor Technology.
    """
    df = _synthetic_universe()
    ctx = _make_context()
    module = SectorNeutralQualitySignal()
    module.pre_compute(df, ctx)

    fin_best = max(ctx.sector_quality_ranks[f"FIN_GOOD{i}"] for i in range(5))
    tech_best = max(ctx.sector_quality_ranks[f"TECH_GOOD{i}"] for i in range(5))
    # Both are the top-ranked name within their own 10-name sector -> percentile 1.0.
    assert math.isclose(fin_best, 1.0, abs_tol=1e-9)
    assert math.isclose(tech_best, 1.0, abs_tol=1e-9)


def test_compute_returns_score_in_valid_range():
    df = _synthetic_universe()
    ctx = _make_context()
    module = SectorNeutralQualitySignal()
    module.pre_compute(df, ctx)

    for _, row in df.iterrows():
        output = module.compute(row, ctx)
        assert -1.0 <= output.score <= 1.0
        assert 0.0 <= output.confidence <= 1.0


def test_engineered_good_ticker_scores_positive():
    df = _synthetic_universe()
    ctx = _make_context()
    module = SectorNeutralQualitySignal()
    module.pre_compute(df, ctx)

    good_row = df[df["Symbol"] == "FIN_GOOD0"].iloc[0]
    output = module.compute(good_row, ctx)
    assert output.score > 0.0


def test_score_formula_midpoint_matches_cross_sectional_momentum_pattern():
    """score = 2 * (percentile - 0.5), same linear remap [0,1] -> [-1,+1]
    used by signals/cross_sectional_momentum.py."""
    ctx = _make_context()
    ctx.sector_quality_ranks = {"MID": 0.5}
    module = SectorNeutralQualitySignal()
    row = pd.Series({SYMBOL_COL: "MID"})
    out = module.compute(row, ctx)
    assert abs(out.score) < 1e-9


# =============================================================================
# Thin-sector exclusion (documented failure mode: never force-rank)
# =============================================================================
def test_thin_sector_excluded_from_ranking():
    """A sector with fewer than MIN_SECTOR_SIZE names this cycle must be
    excluded entirely -- its tickers never appear in sector_quality_ranks."""
    df = _synthetic_universe()
    rng = np.random.RandomState(3)
    thin_rows = []
    for i in range(MIN_SECTOR_SIZE - 1):  # one short of the threshold
        thin_rows.append({
            "Symbol": f"THIN{i}", "sector": "Utilities",
            ACCRUAL_RATIO_COL: rng.uniform(0.1, 0.2),
            GROSS_PROFITABILITY_COL: rng.uniform(0.1, 0.2),
        })
    df = pd.concat([df, pd.DataFrame(thin_rows)], ignore_index=True)

    ctx = _make_context()
    module = SectorNeutralQualitySignal()
    module.pre_compute(df, ctx)

    for i in range(MIN_SECTOR_SIZE - 1):
        assert f"THIN{i}" not in ctx.sector_quality_ranks

    # The other, adequately-sized sectors must still be ranked normally.
    assert "FIN_GOOD0" in ctx.sector_quality_ranks
    assert "TECH_GOOD0" in ctx.sector_quality_ranks


def test_sector_at_exactly_threshold_is_included():
    """A sector with EXACTLY MIN_SECTOR_SIZE names must be ranked (the
    exclusion is a strict '<', not '<=')."""
    rng = np.random.RandomState(5)
    rows = []
    for i in range(MIN_SECTOR_SIZE):
        rows.append({
            "Symbol": f"EXACT{i}", "sector": "Energy",
            ACCRUAL_RATIO_COL: rng.uniform(-0.1, 0.5),
            GROSS_PROFITABILITY_COL: rng.uniform(-0.1, 0.5),
        })
    df = pd.DataFrame(rows)

    ctx = _make_context()
    module = SectorNeutralQualitySignal()
    module.pre_compute(df, ctx)

    for i in range(MIN_SECTOR_SIZE):
        assert f"EXACT{i}" in ctx.sector_quality_ranks


# =============================================================================
# Missing-data handling (no fabrication, CONSTRAINT #4)
# =============================================================================
def test_missing_symbol_column_yields_empty_ranks_no_raise():
    df = pd.DataFrame({"sector": ["Financials", "Technology"]})
    ctx = _make_context()
    module = SectorNeutralQualitySignal()
    module.pre_compute(df, ctx)  # must not raise
    assert ctx.sector_quality_ranks == {}


def test_missing_sector_column_yields_empty_ranks_no_raise():
    df = pd.DataFrame({
        SYMBOL_COL: ["A", "B"],
        ACCRUAL_RATIO_COL: [0.1, 0.2],
        GROSS_PROFITABILITY_COL: [0.1, 0.2],
    })
    ctx = _make_context()
    module = SectorNeutralQualitySignal()
    module.pre_compute(df, ctx)  # must not raise
    assert ctx.sector_quality_ranks == {}


def test_missing_raw_input_columns_yields_empty_ranks_not_fabricated():
    """The live pipeline's state while SNEQR_LIVE_QUALITY_FACTS_ENABLED is off
    (the default): neither accrual_ratio nor gross_profitability is in
    universe_df. The module must degrade honestly rather than fabricate a
    score from unrelated data.
    """
    df = pd.DataFrame({
        SYMBOL_COL: [f"T{i}" for i in range(10)],
        "sector": ["Technology"] * 10,
    })
    ctx = _make_context()
    module = SectorNeutralQualitySignal()
    module.pre_compute(df, ctx)
    assert ctx.sector_quality_ranks == {}


def test_sector_fallback_capitalized_column_name():
    """A defensive fallback to 'Sector' (capitalized) must also work, mirroring
    main_orchestrator.py's own row.get('sector', row.get('Sector', ...)) convention."""
    rng = np.random.RandomState(9)
    rows = [
        {
            "Symbol": f"T{i}", "Sector": "Healthcare",
            ACCRUAL_RATIO_COL: rng.uniform(-0.2, 0.2),
            GROSS_PROFITABILITY_COL: rng.uniform(-0.2, 0.2),
        }
        for i in range(6)
    ]
    df = pd.DataFrame(rows)
    ctx = _make_context()
    module = SectorNeutralQualitySignal()
    module.pre_compute(df, ctx)
    assert len(ctx.sector_quality_ranks) == 6


def test_compute_unknown_ticker_returns_neutral_with_warning():
    ctx = _make_context()
    module = SectorNeutralQualitySignal()
    row = pd.Series({SYMBOL_COL: "UNKNOWN_TICKER"})
    output = module.compute(row, ctx)
    assert output.score == 0.0
    assert output.confidence == 0.0
    assert "WARNING" in output.explanation


def test_compute_empty_ranks_returns_neutral():
    """pre_compute never ran (or degraded to empty) this cycle -- compute()
    must still degrade gracefully, never raise a KeyError."""
    ctx = _make_context()
    module = SectorNeutralQualitySignal()
    row = pd.Series({SYMBOL_COL: "ANYTHING"})
    output = module.compute(row, ctx)
    assert output.score == 0.0
    assert output.confidence == 0.0


# =============================================================================
# No-lookahead / determinism
# =============================================================================
def test_no_cross_cycle_state_leakage():
    """SNEQR is a purely cross-sectional, single-date-snapshot signal (like
    signals/multifactor.py) -- pre_compute has no rolling-window/time-series
    component of its own, so tests/lookahead_check.py::verify_no_lookahead's
    "perturb data after time t, assert output at t is unchanged" harness does
    not map cleanly onto its (row, context) shape (the same structural reason
    tests/test_signals_lookahead.py documents for excluding
    CrossSectionalMomentumSignal's compute() from that harness directly).

    The real no-lookahead-equivalent property for a stateless per-cycle
    context module is PURITY: pre_compute(universe_df, context) must be a
    pure function of its two arguments with no hidden cross-call memory, so
    a later cycle's universe can never leak into an earlier cycle's already-
    computed ranks. This test proves that directly: running pre_compute for
    a "day 2" universe on the SAME module instance immediately after a
    "day 1" universe must not perturb a fresh, independent re-computation of
    day 1's own ranks.
    """
    day1_df = _synthetic_universe(seed=11)
    day2_df = _synthetic_universe(seed=99)
    # Give day 2 a distinctly different (shifted) distribution so any leakage
    # would visibly move day 1's re-computed ranks.
    day2_df[ACCRUAL_RATIO_COL] = day2_df[ACCRUAL_RATIO_COL] + 5.0
    day2_df[GROSS_PROFITABILITY_COL] = day2_df[GROSS_PROFITABILITY_COL] + 5.0

    module = SectorNeutralQualitySignal()

    ctx_baseline = _make_context()
    module.pre_compute(day1_df, ctx_baseline)
    baseline_ranks = dict(ctx_baseline.sector_quality_ranks)

    # Run day 1, then day 2, on the SAME module instance -- then re-run day 1
    # fresh and confirm it reproduces the baseline exactly.
    ctx_seq = _make_context()
    module.pre_compute(day1_df, ctx_seq)
    module.pre_compute(day2_df, ctx_seq)  # would leak into ctx_seq if module held state
    ctx_seq_day1_again = _make_context()
    module.pre_compute(day1_df, ctx_seq_day1_again)

    for ticker, rank in baseline_ranks.items():
        assert math.isclose(ctx_seq_day1_again.sector_quality_ranks[ticker], rank, rel_tol=1e-12)


def test_pre_compute_is_deterministic_and_pure():
    """Calling pre_compute twice with identical inputs (fresh contexts) must
    produce byte-identical ranks -- no random seed, no I/O, no mutable
    module-level cache."""
    df = _synthetic_universe()
    module = SectorNeutralQualitySignal()

    ctx_a = _make_context()
    module.pre_compute(df, ctx_a)
    ctx_b = _make_context()
    module.pre_compute(df, ctx_b)

    assert ctx_a.sector_quality_ranks == ctx_b.sector_quality_ranks


# =============================================================================
# ABC conformance
# =============================================================================
def test_module_conforms_to_signal_module_abc():
    module = SectorNeutralQualitySignal()
    assert isinstance(module, SignalModule)
    assert module.name == "sector_quality_rank"
    assert hasattr(module, "compute")
    assert hasattr(module, "pre_compute")


def test_module_is_registered():
    from signals.registry import global_registry
    assert "sector_quality_rank" in global_registry._modules


def test_weight_registered_in_settings():
    from settings import settings
    assert "sector_quality_rank" in settings.SIGNAL_WEIGHTS



# =============================================================================
# Unbiased within-sector rank: (rank - 1) / (N - 1)
# =============================================================================

def test_five_name_sector_ranks_are_unbiased_hand_worked():
    """Hand-worked, one sector of exactly MIN_SECTOR_SIZE = 5 names with
    strictly increasing quality on both inputs: ranks 1..5 ->
    (r-1)/4 = 0, 0.25, 0.5, 0.75, 1.0 -> scores -1, -0.5, 0, +0.5, +1
    (mean 0). rank(pct=True) gave 0.2..1.0 -> -0.6, -0.2, +0.2, +0.6, +1.0,
    a +0.2 mean bias (+1/N) for every sector."""
    assert MIN_SECTOR_SIZE == 5
    df = pd.DataFrame({
        SYMBOL_COL: [f"Q{i}" for i in range(5)],
        SECTOR_COL: ["Industrials"] * 5,
        ACCRUAL_RATIO_COL: [0.0, 0.1, 0.2, 0.3, 0.4],
        GROSS_PROFITABILITY_COL: [0.1, 0.2, 0.3, 0.4, 0.5],
    })
    ctx = _make_context()
    module = SectorNeutralQualitySignal()
    module.pre_compute(df, ctx)
    ranks = ctx.sector_quality_ranks
    assert len(ranks) == 5
    ordered = sorted(ranks.values())
    assert ordered == pytest.approx([0.0, 0.25, 0.5, 0.75, 1.0], abs=1e-12)
    scores = [module.compute(pd.Series({SYMBOL_COL: t}), ctx).score for t in ranks]
    assert sorted(scores) == pytest.approx([-1.0, -0.5, 0.0, 0.5, 1.0], abs=1e-12)
    assert sum(scores) == pytest.approx(0.0, abs=1e-12)


def test_sector_mean_score_is_zero_for_every_sector():
    df = _synthetic_universe()
    ctx = _make_context()
    module = SectorNeutralQualitySignal()
    module.pre_compute(df, ctx)
    for prefix in ("FIN_", "TECH_"):
        vals = [2.0 * (v - 0.5) for t, v in ctx.sector_quality_ranks.items() if t.startswith(prefix)]
        assert vals, prefix
        assert sum(vals) / len(vals) == pytest.approx(0.0, abs=1e-12)


# =============================================================================
# Small-sector pool (2026-11-21): thin-sector names ranked as one peer group
# =============================================================================

def _thin_rows(sector: str, prefix: str, n: int, base: float) -> list:
    # Strictly increasing quality on both inputs within the block.
    return [{
        SYMBOL_COL: f"{prefix}{i}", SECTOR_COL: sector,
        ACCRUAL_RATIO_COL: base + 0.01 * i, GROSS_PROFITABILITY_COL: base + 0.02 * i,
    } for i in range(n)]


def test_thin_sectors_are_pooled_and_ranked_together_when_pool_is_large_enough():
    """3 Materials + 2 Industrials names: neither sector is rankable alone,
    but the 5-name pool is. They are ranked against each other with the
    same unbiased (r-1)/(N-1) ranks, and the large sectors are unchanged."""
    base_df = _synthetic_universe()
    ctx_base = _make_context()
    SectorNeutralQualitySignal().pre_compute(base_df, ctx_base)

    thin = _thin_rows("Basic Materials", "MAT", 3, 0.10) + _thin_rows("Industrials", "IND", 2, 0.20)
    df = pd.concat([base_df, pd.DataFrame(thin)], ignore_index=True)
    ctx = _make_context()
    SectorNeutralQualitySignal().pre_compute(df, ctx)

    pooled = {t: ctx.sector_quality_ranks[t] for t in ("MAT0", "MAT1", "MAT2", "IND0", "IND1")}
    assert sorted(pooled.values()) == pytest.approx([0.0, 0.25, 0.5, 0.75, 1.0], abs=1e-12)
    # IND* have the higher raw values, so they rank above every MAT* name:
    # one cross-sector peer group, not two tiny within-sector ones.
    assert pooled["IND1"] == pytest.approx(1.0) and pooled["IND0"] == pytest.approx(0.75)
    assert pooled["MAT0"] == pytest.approx(0.0)
    # Adequately sized sectors are ranked exactly as before.
    for t, v in ctx_base.sector_quality_ranks.items():
        assert ctx.sector_quality_ranks[t] == pytest.approx(v, abs=1e-12)


def test_pool_smaller_than_min_sector_size_stays_excluded():
    thin = _thin_rows("Basic Materials", "MAT", 2, 0.10) + _thin_rows("Industrials", "IND", 2, 0.20)
    df = pd.concat([_synthetic_universe(), pd.DataFrame(thin)], ignore_index=True)
    ctx = _make_context()
    SectorNeutralQualitySignal().pre_compute(df, ctx)
    for t in ("MAT0", "MAT1", "IND0", "IND1"):
        assert t not in ctx.sector_quality_ranks
    assert "FIN_GOOD0" in ctx.sector_quality_ranks


def test_pooled_name_with_no_inputs_counts_toward_pool_size_but_is_not_ranked():
    """Pool size counts names regardless of their inputs (same rule as a
    sector), but a pooled name whose inputs are all NaN still gets no rank."""
    thin = _thin_rows("Basic Materials", "MAT", 3, 0.10) + _thin_rows("Industrials", "IND", 2, 0.20)
    thin[0][ACCRUAL_RATIO_COL] = np.nan
    thin[0][GROSS_PROFITABILITY_COL] = np.nan
    df = pd.DataFrame(thin)
    ctx = _make_context()
    SectorNeutralQualitySignal().pre_compute(df, ctx)
    assert "MAT0" not in ctx.sector_quality_ranks
    assert sorted(ctx.sector_quality_ranks.values()) == pytest.approx([0.0, 1 / 3, 2 / 3, 1.0], abs=1e-12)


def test_names_without_a_sector_are_never_pooled():
    rows = _thin_rows("Basic Materials", "MAT", 3, 0.10)
    rows += [{SYMBOL_COL: f"NOSEC{i}", SECTOR_COL: label, ACCRUAL_RATIO_COL: 0.3,
              GROSS_PROFITABILITY_COL: 0.3} for i, label in enumerate([None, np.nan, "  "])]
    ctx = _make_context()
    SectorNeutralQualitySignal().pre_compute(pd.DataFrame(rows), ctx)
    assert ctx.sector_quality_ranks == {}


def test_sector_peer_groups_shapes():
    labels = {f"A{i}": "Tech" for i in range(5)}
    labels.update({"B0": "Energy", "B1": "Energy", "C0": "Utilities", "C1": "Utilities",
                   "C2": "Utilities", "X0": None, "X1": float("nan"), "X2": ""})
    groups = sector_peer_groups(labels)
    assert set(groups) == {"Tech", SMALL_SECTOR_POOL_LABEL}
    assert groups["Tech"] == [f"A{i}" for i in range(5)]
    assert sorted(groups[SMALL_SECTOR_POOL_LABEL]) == ["B0", "B1", "C0", "C1", "C2"]
    del labels["C2"]
    assert set(sector_peer_groups(labels)) == {"Tech"}


def test_pooled_ranks_do_not_depend_on_row_order():
    thin = _thin_rows("Basic Materials", "MAT", 3, 0.10) + _thin_rows("Industrials", "IND", 2, 0.20)
    df = pd.concat([_synthetic_universe(), pd.DataFrame(thin)], ignore_index=True)
    ctx_a, ctx_b = _make_context(), _make_context()
    SectorNeutralQualitySignal().pre_compute(df, ctx_a)
    SectorNeutralQualitySignal().pre_compute(df.sample(frac=1.0, random_state=7), ctx_b)
    assert ctx_a.sector_quality_ranks == pytest.approx(ctx_b.sector_quality_ranks, abs=1e-12)


# =============================================================================
# Honest log text for the live-input flag (SNEQR_LIVE_QUALITY_FACTS_ENABLED)
# =============================================================================

def _no_input_universe() -> pd.DataFrame:
    return pd.DataFrame({
        SYMBOL_COL: [f"T{i}" for i in range(6)],
        "sector": ["Technology"] * 6,
    })


def test_missing_inputs_warning_says_flag_is_off(monkeypatch, caplog):
    from settings import settings as live_settings
    monkeypatch.setattr(live_settings, "SNEQR_LIVE_QUALITY_FACTS_ENABLED", False)
    ctx = _make_context()
    with caplog.at_level("WARNING", logger="signals.sector_quality_rank"):
        SectorNeutralQualitySignal().pre_compute(_no_input_universe(), ctx)
    text = caplog.text
    assert "SNEQR_LIVE_QUALITY_FACTS_ENABLED is off" in text
    assert "not wired" in text
    # The stale "no upstream computation / follow-up task" wording is gone.
    assert "does not yet compute" not in text and "follow-up task" not in text
    assert not ctx.sector_quality_ranks


def test_missing_inputs_warning_when_flag_on_names_the_real_cause(monkeypatch, caplog):
    from settings import settings as live_settings
    monkeypatch.setattr(live_settings, "SNEQR_LIVE_QUALITY_FACTS_ENABLED", True)
    ctx = _make_context()
    with caplog.at_level("WARNING", logger="signals.sector_quality_rank"):
        SectorNeutralQualitySignal().pre_compute(_no_input_universe(), ctx)
    assert "although SNEQR_LIVE_QUALITY_FACTS_ENABLED is on" in caplog.text
    assert not ctx.sector_quality_ranks


def test_all_nan_inputs_with_flag_on_are_reported_as_nan(monkeypatch, caplog):
    from settings import settings as live_settings
    monkeypatch.setattr(live_settings, "SNEQR_LIVE_QUALITY_FACTS_ENABLED", True)
    df = _no_input_universe()
    df[ACCRUAL_RATIO_COL] = np.nan
    df[GROSS_PROFITABILITY_COL] = np.nan
    ctx = _make_context()
    with caplog.at_level("WARNING", logger="signals.sector_quality_rank"):
        SectorNeutralQualitySignal().pre_compute(df, ctx)
    assert "NaN for all 6 tickers" in caplog.text
    assert ctx.sector_quality_ranks == {}


def test_all_nan_inputs_with_flag_off_stay_quiet(monkeypatch, caplog):
    """The offline replays call pre_compute once per date and their early
    dates are legitimately all-NaN: no WARNING per date there."""
    from settings import settings as live_settings
    monkeypatch.setattr(live_settings, "SNEQR_LIVE_QUALITY_FACTS_ENABLED", False)
    df = _no_input_universe()
    df[ACCRUAL_RATIO_COL] = np.nan
    df[GROSS_PROFITABILITY_COL] = np.nan
    with caplog.at_level("WARNING", logger="signals.sector_quality_rank"):
        SectorNeutralQualitySignal().pre_compute(df, _make_context())
    assert "NaN for all" not in caplog.text
