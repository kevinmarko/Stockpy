"""Tests for validation/lab_stats.py (paper lab phase 1 statistics)."""
from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from validation import lab_stats as ls


def _days(n: int) -> pd.DatetimeIndex:
    return pd.bdate_range("2010-01-04", periods=n)


def test_clear_positive_mean_gives_small_p_better():
    rng = np.random.default_rng(1)
    d = pd.Series(rng.normal(0.001, 0.005, 2000), index=_days(2000))
    out = ls.moving_block_bootstrap_mean(d, n_draws=2000)
    assert out["reason"] is None
    assert out["p_better"] < 0.01
    assert out["p_worse"] > 0.99
    assert out["mean_annualized"] == pytest.approx(out["mean_daily"] * 252.0)
    assert out["ci90_low_annualized"] < out["mean_annualized"] < out["ci90_high_annualized"]


def test_negative_mean_gives_small_p_worse():
    rng = np.random.default_rng(2)
    d = pd.Series(rng.normal(-0.001, 0.005, 2000), index=_days(2000))
    out = ls.moving_block_bootstrap_mean(d, n_draws=2000)
    assert out["p_worse"] < 0.01
    assert out["p_better"] > 0.99


def test_noise_is_not_significant_and_p_values_are_bounded():
    rng = np.random.default_rng(3)
    d = pd.Series(rng.normal(0.0, 0.005, 1500), index=_days(1500))
    d = d - d.mean()  # exact zero mean
    out = ls.moving_block_bootstrap_mean(d, n_draws=2000)
    assert 0.2 < out["p_better"] < 0.8
    assert 0.0 < out["p_better"] <= 1.0 and 0.0 < out["p_worse"] <= 1.0


def test_seeded_and_reproducible():
    rng = np.random.default_rng(4)
    d = pd.Series(rng.normal(0.0002, 0.004, 800), index=_days(800))
    a = ls.moving_block_bootstrap_mean(d, n_draws=1000, seed=7)
    b = ls.moving_block_bootstrap_mean(d, n_draws=1000, seed=7)
    c = ls.moving_block_bootstrap_mean(d, n_draws=1000, seed=8)
    assert a == b
    assert a["p_better"] != c["p_better"] or a["ci90_low_annualized"] != c["ci90_low_annualized"]


def test_registered_defaults():
    assert ls.DEFAULT_BLOCK_LEN == 20
    assert ls.DEFAULT_N_DRAWS == 10_000
    d = pd.Series(np.linspace(-0.01, 0.012, 300), index=_days(300))
    out = ls.moving_block_bootstrap_mean(d, n_draws=200)
    assert out["block_len"] == 20 and out["seed"] == ls.DEFAULT_SEED


def test_blocks_respect_serial_correlation():
    """With strongly autocorrelated d_t, 20-day blocks give a wider interval
    than 1-day blocks (which would understate the uncertainty)."""
    rng = np.random.default_rng(5)
    e = rng.normal(0, 0.003, 3000)
    x = np.empty_like(e)
    x[0] = e[0]
    for t in range(1, len(e)):
        x[t] = 0.9 * x[t - 1] + e[t]
    d = pd.Series(x, index=_days(len(x)))
    wide = ls.moving_block_bootstrap_mean(d, block_len=20, n_draws=2000)
    narrow = ls.moving_block_bootstrap_mean(d, block_len=1, n_draws=2000)
    w = wide["ci90_high_annualized"] - wide["ci90_low_annualized"]
    n = narrow["ci90_high_annualized"] - narrow["ci90_low_annualized"]
    assert w > 1.5 * n


def test_too_short_returns_none_with_reason():
    d = pd.Series([0.01] * 30, index=_days(30))
    out = ls.moving_block_bootstrap_mean(d)
    assert out["p_better"] is None and out["mean_daily"] is None
    assert "only 30" in out["reason"]


def test_non_finite_days_are_dropped():
    vals = np.r_[np.full(100, 0.001), [np.nan, np.inf, -np.inf]]
    d = pd.Series(vals, index=_days(len(vals)))
    out = ls.moving_block_bootstrap_mean(d, n_draws=200)
    assert out["n"] == 100


def test_sharpe_drawdown_and_correlation():
    idx = _days(252)
    r = pd.Series(np.tile([0.01, -0.005], 126), index=idx)
    sr = ls.annualized_sharpe(r)
    assert sr == pytest.approx(r.mean() / r.std(ddof=1) * math.sqrt(252))
    assert ls.annualized_sharpe(pd.Series(0.001, index=idx)) is None
    dd = ls.max_drawdown(pd.Series([0.1, -0.5, 0.2], index=_days(3)))
    assert dd == pytest.approx(-0.5)
    assert ls.max_drawdown(pd.Series(dtype=float)) is None
    assert ls.return_correlation(r, r) == pytest.approx(1.0)
    assert ls.return_correlation(r.iloc[:10], r.iloc[:10]) is None


def test_detectable_gain_matches_lab_readme_numbers():
    # lab_README.md: 12 months at rho 0.95 detects about 0.79;
    # l1_momentum.md: 21 years at rho 0.9 detects about 0.24.
    assert ls.detectable_sharpe_gain(1.0, 0.95) == pytest.approx(0.79, abs=0.01)
    assert ls.detectable_sharpe_gain(21.0, 0.9) == pytest.approx(0.24, abs=0.01)
    assert ls.detectable_sharpe_gain(0.0, 0.9) is None
    assert ls.detectable_sharpe_gain(10.0, 1.0) is None


# ---------------------------------------------------------------------------
# The multiple-testing guard (lab_README.md, signed off 2026-11-25)
# ---------------------------------------------------------------------------

FAMILY = tuple(f"g{i}" for i in range(1, 9))


def test_holm_thresholds_are_the_registered_ones():
    thr = ls.holm_thresholds(8)
    expected = [0.00625, 0.00714, 0.00833, 0.0100, 0.0125, 0.0167, 0.0250, 0.0500]
    assert thr == pytest.approx(expected, abs=5e-5)  # the README rounds to 3 significant figures
    assert thr[0] == 0.05 / 8 and thr[-1] == 0.05
    with pytest.raises(ValueError):
        ls.holm_thresholds(0)
    with pytest.raises(ValueError):
        ls.holm_thresholds(3, alpha=1.0)


def test_holm_hand_worked_example_with_an_early_stop():
    # Sorted: g1 0.001 (<= .00625 pass), g2 0.006 (<= .00714 pass),
    # g3 0.009 (> .00833 FAIL) -> g4 0.0101 would clear .0100? no, and
    # g5 0.012 would clear .0125 on its own but the step-down has stopped.
    p = {"g1": 0.001, "g2": 0.006, "g3": 0.009, "g4": 0.0101, "g5": 0.012,
         "g6": 0.3, "g7": 0.6, "g8": 0.9}
    out = ls.holm_step_down(p, FAMILY)
    passes = {g: r["passes"] for g, r in out["groups"].items()}
    assert passes == {"g1": True, "g2": True, "g3": False, "g4": False, "g5": False,
                      "g6": False, "g7": False, "g8": False}
    assert out["order"][:3] == ["g1", "g2", "g3"]
    assert out["groups"]["g5"]["threshold"] == pytest.approx(0.0125)
    assert out["m"] == 8


def test_holm_unread_groups_count_as_p_one_and_m_stays_fixed():
    # Only one read so far: it faces the strictest threshold, 0.05 / 8.
    out = ls.holm_step_down({"g3": 0.006}, FAMILY)
    g3 = out["groups"]["g3"]
    assert out["m"] == 8 and g3["rank"] == 1 and g3["threshold"] == pytest.approx(0.00625)
    assert g3["passes"] is True
    assert ls.holm_step_down({"g3": 0.007}, FAMILY)["groups"]["g3"]["passes"] is False
    for g in FAMILY:
        if g != "g3":
            row = out["groups"][g]
            assert row == {**row, "p": 1.0, "read": False, "passes": False}
    # None and non-finite are unread too, never a pass.
    for bad in (None, float("nan"), float("inf")):
        r = ls.holm_step_down({"g1": bad}, FAMILY)["groups"]["g1"]
        assert r["read"] is False and r["passes"] is False


def test_holm_a_later_read_never_undoes_an_earlier_pass():
    first = ls.holm_step_down({"g1": 0.004}, FAMILY)
    assert first["groups"]["g1"]["passes"]
    rng = np.random.default_rng(11)
    for _ in range(200):
        later = {"g1": 0.004}
        for g in rng.choice(FAMILY[1:], size=rng.integers(1, 8), replace=False):
            later[str(g)] = float(rng.uniform(0, 1))
        assert ls.holm_step_down(later, FAMILY)["groups"]["g1"]["passes"], later


def test_holm_ties_share_a_verdict_and_order_is_deterministic():
    tie = {"g2": 0.007, "g1": 0.007}
    out = ls.holm_step_down(tie, FAMILY)
    assert out["order"][:2] == ["g1", "g2"]
    # 0.007 fails rank 1 (0.00625), so both fail even though rank 2 is 0.00714.
    assert out["groups"]["g1"]["passes"] is False and out["groups"]["g2"]["passes"] is False
    both = ls.holm_step_down({"g1": 0.006, "g2": 0.006}, FAMILY)
    assert both["groups"]["g1"]["passes"] and both["groups"]["g2"]["passes"]


def test_holm_refuses_inputs_that_would_change_the_family():
    with pytest.raises(ValueError, match="outside the fixed family"):
        ls.holm_step_down({"l9_random_lottery": 0.001}, FAMILY)
    with pytest.raises(ValueError, match="outside"):
        ls.holm_step_down({"g1": 1.5}, FAMILY)
    with pytest.raises(ValueError):
        ls.holm_step_down({"g1": -0.1}, FAMILY)
    with pytest.raises(ValueError):
        ls.holm_step_down({}, ("a", "a"))
    with pytest.raises(ValueError):
        ls.holm_step_down({}, ())


def test_holm_boundary_p_equal_to_threshold_passes():
    out = ls.holm_step_down({"g1": 0.05 / 8}, FAMILY)
    assert out["groups"]["g1"]["passes"] is True


def test_beats_lottery_is_strict_and_fails_closed():
    assert ls.beats_lottery(0.031, 0.03)["passes"] is True
    assert ls.beats_lottery(0.03, 0.03)["passes"] is False  # "higher than", not "at least"
    assert ls.beats_lottery(-0.01, -0.02)["passes"] is True
    for e, bar in ((None, 0.01), (0.05, None), (float("nan"), 0.01), (0.05, float("inf")), (True, 0.0)):
        out = ls.beats_lottery(e, bar)
        assert out["passes"] is False and out["measurable"] is False
        assert out["reason"].startswith("unavailable")


def test_max_drawdown_counts_a_first_day_loss():
    """Audit w043 (2026-11-30): the running peak starts at the starting capital
    1.0, so a loss on the very first day is a drawdown. ``equity.cummax()``
    alone read ``[-0.60, 0.0, 0.001]`` as 0.0 (the peak started at 0.40)."""
    dd = ls.max_drawdown(pd.Series([-0.60, 0.0, 0.001], index=_days(3)))
    assert dd == pytest.approx(-0.60)
    # A first-day gain keeps the old behaviour (the peak is above 1.0 anyway).
    assert ls.max_drawdown(pd.Series([0.1, -0.5, 0.2], index=_days(3))) == pytest.approx(-0.5)


# --- Wave-2 amendments (lab_README.md, 2026-12-08): alpha against the control ---------------

def _alpha_pair(n=1500, alpha_daily=0.0003, beta=0.5, seed=1):
    rng = np.random.default_rng(seed)
    idx = _days(n)
    c = pd.Series(rng.normal(0.0004, 0.01, n), index=idx)
    t = beta * c + alpha_daily + pd.Series(rng.normal(0, 0.004, n), index=idx)
    return t, c


def test_alpha_point_estimate_equals_the_books_beta_alpha():
    from validation.lab_price_books import beta_alpha

    t, c = _alpha_pair()
    out = ls.alpha_vs_control_bootstrap(t, c, n_draws=500)
    ref = beta_alpha(t, c)
    assert out["reason"] is None and out["metric"] == "alpha_vs_control"
    assert out["beta"] == pytest.approx(ref["beta"], rel=1e-9)
    assert out["alpha_annualized"] == pytest.approx(ref["alpha_annualized"], rel=1e-9)
    assert out["alpha_annualized"] == pytest.approx(out["alpha_daily"] * 252.0)
    assert out["n"] == ref["days"] and out["n_draws_used"] == 500


def test_a_planted_alpha_is_detected_and_no_alpha_is_not():
    t, c = _alpha_pair(alpha_daily=0.0005)
    hit = ls.alpha_vs_control_bootstrap(t, c, n_draws=2000)
    assert hit["p_better"] < 0.01 and hit["p_worse"] > 0.99
    assert hit["ci90_low_annualized"] < hit["alpha_annualized"] < hit["ci90_high_annualized"]
    t0, c0 = _alpha_pair(alpha_daily=0.0, seed=7)
    null = ls.alpha_vs_control_bootstrap(t0, c0, n_draws=2000)
    assert null["p_better"] > 0.05


def test_alpha_is_beta_neutral_where_raw_d_t_is_not():
    # A half-beta arm in a rising market: raw d_t is negative (it earns less), alpha is not.
    rng = np.random.default_rng(3)
    idx = _days(2000)
    c = pd.Series(rng.normal(0.0008, 0.01, 2000), index=idx)
    t = 0.5 * c + pd.Series(rng.normal(0.0002, 0.001, 2000), index=idx)
    raw = ls.moving_block_bootstrap_mean(t - c, n_draws=1000)
    alpha = ls.alpha_vs_control_bootstrap(t, c, n_draws=1000)
    assert raw["p_better"] > 0.99 and alpha["p_better"] < 0.01


def test_alpha_refits_beta_in_every_resample():
    # With a small sample and noisy beta, holding beta at its full-sample value would give a
    # tighter interval than refitting does. Compare against a fixed-beta bootstrap of the same days.
    t, c = _alpha_pair(n=300, seed=11)
    out = ls.alpha_vs_control_bootstrap(t, c, n_draws=3000, seed=5)
    tv, cv = t.to_numpy(), c.to_numpy()
    beta = out["beta"]
    resid = tv - beta * cv
    fixed = ls.moving_block_bootstrap_mean(pd.Series(resid, index=t.index), n_draws=3000, seed=5)
    width_refit = out["ci90_high_annualized"] - out["ci90_low_annualized"]
    width_fixed = fixed["ci90_high_annualized"] - fixed["ci90_low_annualized"]
    assert width_refit > width_fixed * 1.001


def test_alpha_is_deterministic_and_honest_about_gaps():
    t, c = _alpha_pair(n=400)
    a = ls.alpha_vs_control_bootstrap(t, c, n_draws=300, seed=9)
    b = ls.alpha_vs_control_bootstrap(t, c, n_draws=300, seed=9)
    assert a == b
    short = ls.alpha_vs_control_bootstrap(t.iloc[:30], c.iloc[:30])
    assert short["p_better"] is None and short["alpha_annualized"] is None and "only 30" in short["reason"]
    flat = ls.alpha_vs_control_bootstrap(t, pd.Series(0.001, index=c.index))
    assert flat["p_better"] is None and "no variance" in flat["reason"]
    gappy = t.copy()
    gappy.iloc[::2] = np.nan
    assert ls.alpha_vs_control_bootstrap(gappy, c)["n"] == 200  # common finite days only


def test_percentile_rank_is_a_mid_rank_and_never_invented():
    sample = [1.0, 2.0, 3.0, 4.0]
    assert ls.percentile_rank(2.5, sample) == 0.5
    assert ls.percentile_rank(10.0, sample) == 1.0 and ls.percentile_rank(-1.0, sample) == 0.0
    assert ls.percentile_rank(2.0, sample) == pytest.approx(0.375)  # one below, one equal: (1 + .5) / 4
    assert ls.percentile_rank(5.0, [5.0, 5.0]) == 0.5
    assert ls.percentile_rank(1.0, [float("nan"), None, 3.0]) == 0.0  # non-finite draws are left out
    assert ls.percentile_rank(None, sample) is None and ls.percentile_rank(float("nan"), sample) is None
    assert ls.percentile_rank(1.0, []) is None and ls.percentile_rank(1.0, [float("nan")]) is None
