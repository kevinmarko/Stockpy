"""A good record with few losses must not be sized at zero.

``bootstrap_kelly_confidence`` resamples the trade returns. With 2 losses in 30
trades about 1 resample in 8 holds no loss at all, so its payoff ratio is
undefined; that resample used to score 0, and with more than 5% such resamples
the 5th percentile (the live size) was 0. See
docs/known_issues/kelly_lower_bound_rare_losses_2026_12.md.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from sizing import kelly


FRACTION, CAP = 0.5, 0.20


def _returns(n_wins: int, n: int = 30, win: float = 0.05, loss: float = -0.03) -> np.ndarray:
    return np.array([win] * n_wins + [loss] * (n - n_wins))


def test_lower_bound_never_falls_as_wins_replace_losses():
    lows = [kelly.bootstrap_kelly_confidence(_returns(w), 1000, FRACTION, CAP)[0] for w in range(15, 30)]
    assert all(b >= a - 1e-12 for a, b in zip(lows, lows[1:])), lows
    assert lows[-1] == pytest.approx(CAP)
    assert lows[-2] == pytest.approx(CAP)


@pytest.mark.parametrize("fraction,cap", [(0.5, 0.20), (0.25, 0.20), (0.1, 0.20), (0.5, 1.0)])
def test_every_percentile_is_monotone_and_capped(fraction, cap):
    prev = (0.0, 0.0, 0.0)
    for w in range(1, 30):
        now = kelly.bootstrap_kelly_confidence(_returns(w), 500, fraction, cap)
        assert all(0.0 <= x <= cap for x in now)
        assert all(b >= a - 1e-12 for a, b in zip(prev, now)), (w, prev, now)
        prev = now


def test_no_loss_resample_uses_the_no_loss_limit_of_kelly():
    """b -> infinity in f* = p - (1 - p) / b leaves f* = p: breakevens still count."""
    big_b = kelly.fractional_kelly(0.6, 1e9, fraction=FRACTION, cap=1.0)
    assert kelly._resample_kelly(np.array([0.05] * 6 + [0.0] * 4), FRACTION, 1.0) == pytest.approx(big_b, abs=1e-6)
    assert kelly._resample_kelly(np.array([0.05] * 10), FRACTION, CAP) == CAP


@pytest.mark.parametrize("sample", [[0.0] * 5, [-0.03] * 5, [0.0, -0.03]])
def test_resample_without_a_win_is_zero(sample):
    assert kelly._resample_kelly(np.array(sample), FRACTION, CAP) == 0.0


@pytest.mark.parametrize("sample", [[0.05] * 40, [0.05] * 40 + [-1e-14]])
def test_whole_record_without_a_loss_still_gives_no_kelly_size(sample):
    """Undefined payoff on the WHOLE record is not evidence of an edge: unchanged."""
    assert kelly.bootstrap_kelly_confidence(np.array(sample), 200, FRACTION, CAP) == (0.0, 0.0, 0.0)


def test_records_whose_resamples_all_hold_a_loss_are_unchanged():
    """The old formula, inline: the fix touches only no-loss resamples."""
    ret = _returns(18)
    rng = np.random.default_rng(42)
    old = []
    for _ in range(1000):
        s = rng.choice(ret, size=len(ret), replace=True)
        w, l = s[s > 0], s[s < 0]
        assert len(l) > 0
        old.append(kelly.fractional_kelly(len(w) / len(s), w.mean() / abs(l.mean()), FRACTION, CAP))
    want = tuple(float(np.percentile(old, q)) for q in (5, 50, 95))
    assert kelly.bootstrap_kelly_confidence(ret, 1000, FRACTION, CAP) == want


def _closed(n_wins: int, n: int = 30) -> pd.DataFrame:
    t0 = datetime(2026, 12, 1)
    rows = []
    for i, r in enumerate(_returns(n_wins, n)):
        rows.append({
            "symbol": f"S{i}", "strategy": "main_pipeline", "side": "LONG", "qty": 1.0,
            "entry_price": 100.0, "exit_price": 100.0 * (1 + r),
            "entry_ts": t0 + timedelta(hours=i), "exit_ts": t0 + timedelta(days=5, hours=i),
        })
    return pd.DataFrame(rows)


def test_production_aggregate_path_sizes_a_28_win_record():
    w, n, _n_all, tag = kelly.aggregate_kelly_lower_bound(_closed(28), fraction=FRACTION, cap=CAP)
    assert n == 30 and tag.startswith("aggregate_kelly_5th_pct")
    assert w == pytest.approx(CAP)
    w_all, *_rest, tag_all = kelly.aggregate_kelly_lower_bound(_closed(30), fraction=FRACTION, cap=CAP)
    assert math.isnan(w_all) and "undefined_payoff" in tag_all


def test_one_ruinous_loss_among_many_small_wins_still_sizes_zero():
    """29 wins of 1% and one 50% loss lose money on average: the no-loss draws
    (about 37%) score high, but they can never lift the 5th percentile."""
    k5, k50, _ = kelly.bootstrap_kelly_confidence(np.array([0.01] * 29 + [-0.50]), 1000, FRACTION, CAP)
    assert k5 == 0.0 and k50 == 0.0


@pytest.mark.parametrize("n_wins", [20, 25, 28, 29])
def test_cluster_bootstrap_report_matches_production(n_wins):
    from validation.cluster_bootstrap import _kelly_from_sums, cluster_bootstrap_stats

    ret = _returns(n_wins)
    k5, k50, _ = kelly.bootstrap_kelly_confidence(ret, 1000, FRACTION, CAP)
    got = cluster_bootstrap_stats(ret, list(range(len(ret))), n_bootstraps=1000,
                                  fraction=FRACTION, cap=CAP)["kelly"]["iid"]
    assert got["k5"] == pytest.approx(k5) and got["k50"] == pytest.approx(k50)
    # [n, n_win, sum_win, n_loss, sum_loss]: no loss, no win, only breakevens, rounding-size loss
    sums = np.array([[10, 6, 0.3, 0, 0.0], [10, 0, 0.0, 5, -0.2], [10, 0, 0.0, 0, 0.0], [10, 9, 0.4, 1, -1e-14]])
    assert _kelly_from_sums(sums, 0.5, 1.0) == pytest.approx([0.3, 0.0, 0.0, 0.45])


@pytest.mark.parametrize("n,n_losses,win,loss", [(30, 3, 0.03, -0.08), (100, 3, 0.02, -0.10)])
def test_three_losses_are_affected_too(n, n_losses, win, loss):
    """Under 5% of these resamples hold no loss, yet scoring them 0 still pulled the 5th percentile down."""
    ret = _returns(n - n_losses, n, win, loss)
    rng = np.random.default_rng(42)
    old = []
    for _ in range(1000):
        s = rng.choice(ret, size=n, replace=True)
        w, l = s[s > 0], s[s < 0]
        old.append(kelly.fractional_kelly(len(w) / n, w.mean() / abs(l.mean()), FRACTION, CAP) if len(l) else 0.0)
    assert kelly.bootstrap_kelly_confidence(ret, 1000, FRACTION, CAP)[0] > np.percentile(old, 5) + 0.01


@pytest.mark.parametrize("fraction,cap", [(math.nan, 0.2), (0.5, math.nan), (0.5, -1.0), (-0.5, 0.2)])
def test_an_unusable_fraction_or_cap_scores_zero_in_both_copies(fraction, cap):
    from validation.cluster_bootstrap import _kelly_from_sums

    assert kelly._resample_kelly(np.array([0.05] * 10), fraction, cap) == 0.0
    assert _kelly_from_sums(np.array([[10.0, 10.0, 0.5, 0.0, 0.0]]), fraction, cap)[0] == 0.0
