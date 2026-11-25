"""Tests for validation/cluster_bootstrap.py (diagnostic session-clustered bootstrap)."""
import numpy as np
import pytest

from sizing.kelly import bootstrap_kelly_confidence
from validation.cluster_bootstrap import (
    EFFECTIVE_N_CAVEAT,
    SMALL_G,
    cluster_bootstrap_stats,
    design_effect_anova,
)

B = 2_000


def _clustered(n_sessions=8, per=6, seed=0):
    """Strong shared shock per session, small idiosyncratic noise."""
    rng = np.random.default_rng(seed)
    rets, labs = [], []
    for g in range(n_sessions):
        shock = rng.normal(0.0, 0.05)
        for _ in range(per):
            rets.append(shock + rng.normal(0.0, 0.005))
            labs.append(f"2026-10-{g + 1:02d}")
    return rets, labs


def _unclustered(n_sessions=8, per=6, seed=0):
    """Same sizes, but returns drawn iid: the session label carries no information."""
    rng = np.random.default_rng(seed)
    rets = list(rng.normal(0.0, 0.05, size=n_sessions * per))
    labs = [f"2026-10-{g + 1:02d}" for g in range(n_sessions) for _ in range(per)]
    return rets, labs


def test_clustered_trades_have_design_effect_well_above_one():
    s = cluster_bootstrap_stats(*_clustered(n_sessions=12), n_bootstraps=B)
    assert s["design_effect"] > 3.0
    assert s["design_effect_ci"]["low"] <= s["design_effect"] <= s["design_effect_ci"]["high"]
    assert s["effective_n"] < s["n_trades"] / 3.0
    ci_iid, ci_cl = s["mean_ci_iid"], s["mean_ci_cluster"]
    assert (ci_cl["high"] - ci_cl["low"]) > (ci_iid["high"] - ci_iid["low"])


def test_unclustered_trades_have_design_effect_near_one():
    # Many sessions: with only a handful the design effect itself is noisy (small G).
    s = cluster_bootstrap_stats(*_unclustered(n_sessions=40, per=3), n_bootstraps=B)
    assert 0.6 < s["design_effect"] < 1.5


def test_singleton_clusters_reproduce_the_iid_bootstrap_exactly():
    rets, _ = _unclustered()
    s = cluster_bootstrap_stats(rets, list(range(len(rets))), n_bootstraps=B)
    assert s["design_effect"] == pytest.approx(1.0)
    assert s["mean_ci_cluster"] == s["mean_ci_iid"]


def test_one_session_gives_no_cluster_interval_with_a_reason():
    rets = [0.02, -0.01, 0.03, -0.04]
    s = cluster_bootstrap_stats(rets, ["2026-10-09"] * 4, n_bootstraps=B)
    assert s["n_clusters"] == 1
    assert s["mean_ci_cluster"] is None and s["var_cluster"] is None
    assert s["design_effect"] is None and s["effective_n"] is None
    assert "at least 2" in s["reasons"]["cluster"]
    assert s["reasons"]["design_effect"]
    assert s["mean_ci_iid"] is not None  # the iid interval still exists
    assert s["kelly"]["cluster"] is None and "at least 2" in s["kelly"]["reason"]
    assert s["kelly"]["iid"] is not None


def test_few_clusters_note_and_many_clusters_no_note():
    few = cluster_bootstrap_stats(*_clustered(n_sessions=5), n_bootstraps=B)
    assert any("unreliable" in n for n in few["notes"])
    many = cluster_bootstrap_stats(*_clustered(n_sessions=SMALL_G + 2), n_bootstraps=B)
    assert not any("unreliable" in n for n in many["notes"])


def test_deterministic_for_a_seed_and_seed_matters():
    a = cluster_bootstrap_stats(*_clustered(), n_bootstraps=B, seed=7)
    b = cluster_bootstrap_stats(*_clustered(), n_bootstraps=B, seed=7)
    c = cluster_bootstrap_stats(*_clustered(), n_bootstraps=B, seed=8)
    assert a == b
    assert a["mean_ci_cluster"] != c["mean_ci_cluster"]


def test_iid_kelly_matches_the_production_bootstrap_estimator():
    rng = np.random.default_rng(3)
    rets = np.where(rng.random(60) < 0.6, rng.uniform(0.01, 0.06, 60), -rng.uniform(0.01, 0.04, 60))
    s = cluster_bootstrap_stats(rets, list(range(60)), n_bootstraps=1000, seed=42,
                                fraction=0.5, cap=0.2)
    k5, k50, _ = bootstrap_kelly_confidence(rets, n_bootstraps=1000, fraction=0.5, cap=0.2)
    assert s["kelly"]["iid"]["k5"] == pytest.approx(k5, abs=1e-9)
    assert s["kelly"]["iid"]["k50"] == pytest.approx(k50, abs=1e-9)
    assert s["kelly"]["point"] > 0


def test_clustered_kelly_lower_bound_is_not_above_iid():
    rng = np.random.default_rng(5)
    rets, labs = [], []
    for g in range(8):
        shock = rng.normal(0.01, 0.03)
        for _ in range(6):
            rets.append(shock + rng.normal(0.0, 0.01))
            labs.append(g)
    s = cluster_bootstrap_stats(rets, labs, n_bootstraps=B)
    assert s["kelly"]["cluster"]["k5"] <= s["kelly"]["iid"]["k5"] + 1e-12


def test_no_losing_trade_kelly_is_none_with_reason_not_zero():
    s = cluster_bootstrap_stats([0.01, 0.02, 0.03], ["a", "b", "c"], n_bootstraps=B)
    assert s["kelly"]["point"] is None and s["kelly"]["iid"] is None
    assert "undefined" in s["kelly"]["reason"]


def test_unusable_rows_are_dropped_and_counted():
    s = cluster_bootstrap_stats([0.01, float("nan"), None, -0.02, 0.03],
                                ["a", "a", "b", None, "b"], n_bootstraps=B)
    assert s["n_trades"] == 2 and s["n_dropped"] == 3


def test_empty_and_tiny_inputs_are_none_never_zero():
    s = cluster_bootstrap_stats([], [], n_bootstraps=B)
    assert s["mean_return"] is None and s["mean_ci_iid"] is None
    assert s["max_cluster_share"] is None and s["top3_cluster_share"] is None
    assert s["kelly"]["point"] is None
    one = cluster_bootstrap_stats([0.01], ["a"], n_bootstraps=B)
    assert one["mean_ci_iid"] is None and "n=1" in one["reasons"]["iid"]


def test_session_shares():
    s = cluster_bootstrap_stats([0.01] * 6 + [-0.01] * 4, list("aaaaabbccd"), n_bootstraps=B)
    assert s["max_cluster_share"] == pytest.approx(0.5)
    assert s["top3_cluster_share"] == pytest.approx(0.9)
    assert s["trades_per_cluster"] == {"a": 5, "b": 2, "c": 2, "d": 1}


# ---------------------------------------------------------------------------
# Design effect / effective n (analytic ANOVA estimator, review finding 3)
# ---------------------------------------------------------------------------

def test_fewer_than_small_g_sessions_gives_no_design_effect_but_keeps_the_cluster_ci():
    s = cluster_bootstrap_stats(*_clustered(n_sessions=SMALL_G - 1), n_bootstraps=B)
    for key in ("design_effect", "design_effect_ci", "effective_n", "effective_n_ci", "icc", "icc_ci"):
        assert s[key] is None, key
    assert "too few sessions to estimate" in s["reasons"]["design_effect"]
    assert s["mean_ci_cluster"] is not None  # the session-resampled interval stays
    assert s["effective_n_caveat"] == EFFECTIVE_N_CAVEAT


def test_caveat_is_always_reported():
    for rets, labs in (_clustered(n_sessions=1), _clustered(n_sessions=5), _unclustered(n_sessions=20)):
        s = cluster_bootstrap_stats(rets, labs, n_bootstraps=200)
        assert "upper bound" in s["effective_n_caveat"]
        assert "entry session" in s["effective_n_caveat"]
    assert cluster_bootstrap_stats([], [], n_bootstraps=200)["effective_n_caveat"] == EFFECTIVE_N_CAVEAT


def test_effective_n_never_exceeds_n_and_is_none_under_small_g_seeded():
    """iid returns randomly split into sessions: the old bootstrap-variance ratio
    put n/deff above n in most such runs. Now it is capped, and None below SMALL_G."""
    rng = np.random.default_rng(20261125)
    seen_capped = 0
    for _ in range(200):
        n = int(rng.integers(20, 60))
        g = int(rng.integers(2, 25))
        labs = np.sort(rng.integers(0, g, n))
        rets = rng.normal(0.0, 0.05, n)
        de = design_effect_anova(rets, list(labs))
        n_clusters = len(np.unique(labs))
        if de["effective_n"] is not None:
            assert de["effective_n"] <= n + 1e-9
            assert de["effective_n_ci"]["low"] <= de["effective_n_ci"]["high"] <= n + 1e-9
            seen_capped += de["design_effect"] < 1.0
        if n_clusters < SMALL_G:
            s = cluster_bootstrap_stats(rets, list(labs), n_bootstraps=50)
            assert s["effective_n"] is None and s["design_effect"] is None
    assert seen_capped > 0  # the cap was actually exercised


def test_design_effect_interval_covers_the_truth_near_nominal():
    """Normal returns with a known ICC: the F-based 95% interval covers the true
    design effect 1 + (m~ - 1) * rho close to 95% of the time (seeded)."""
    rng = np.random.default_rng(7)
    hits, reps = 0, 300
    for i in range(reps):
        rho = 0.0 if i % 2 else 0.3
        g = 15
        labs = np.sort(np.concatenate([np.arange(g), rng.integers(0, g, 18)]))
        x = rng.normal(0, np.sqrt(rho), g)[labs] + rng.normal(0, np.sqrt(1 - rho), len(labs))
        de = design_effect_anova(x, list(labs))
        true = 1 + (de["mean_cluster_size_weighted"] - 1) * rho
        hits += de["design_effect_ci"]["low"] <= true <= de["design_effect_ci"]["high"]
    assert 0.88 <= hits / reps <= 0.99


def test_design_effect_below_one_caps_effective_n_with_a_note():
    # Sessions with identical means but spread inside: ICC < 0 -> deff < 1.
    labs = [g for g in range(12) for _ in range(3)]
    rets = [v for _ in range(12) for v in (-0.05, 0.0, 0.05)]
    s = cluster_bootstrap_stats(rets, labs, n_bootstraps=200)
    assert s["design_effect"] < 1.0
    assert s["effective_n"] == pytest.approx(36.0)
    assert s["effective_n_ci"]["high"] == pytest.approx(36.0)
    assert any("capped at n" in n for n in s["notes"])


def test_degenerate_within_session_variance_is_none_with_reason():
    labs = [g for g in range(12) for _ in range(2)]
    rets = [0.01 * g for g in range(12) for _ in range(2)]
    s = cluster_bootstrap_stats(rets, labs, n_bootstraps=200)
    assert s["design_effect"] is None and s["effective_n"] is None
    assert "degenerate" in s["reasons"]["design_effect"]
