"""
InvestYo Quant Platform - Fractional Kelly Sizing Tests
==========================================================
Unit tests for sizing/kelly.py: fractional_kelly known scenarios and
estimate_win_rate_and_payoff's trade-history estimation.
"""

import math
import pandas as pd
import pytest

from sizing.kelly import fractional_kelly, estimate_win_rate_and_payoff, MIN_TRADES_REQUIRED


# =============================================================================
# fractional_kelly: known scenarios
# =============================================================================
def test_fractional_kelly_p55_b2_does_not_cap():
    """p=0.55, b=2 -> full Kelly = 0.325, half = 0.1625, cap (0.20) doesn't bind."""
    f_star = (0.55 * 2 - (1 - 0.55)) / 2
    assert math.isclose(f_star, 0.325, rel_tol=1e-9)

    half = fractional_kelly(p=0.55, b=2.0, fraction=0.5, cap=0.20)
    assert math.isclose(half, 0.1625, rel_tol=1e-9)

    full = fractional_kelly(p=0.55, b=2.0, fraction=1.0, cap=1.0)
    assert math.isclose(full, 0.325, rel_tol=1e-9)


def test_fractional_kelly_p70_b3_is_capped():
    """p=0.7, b=3 -> full Kelly = 0.6, half = 0.3, capped to 0.20."""
    f_star = (0.7 * 3 - (1 - 0.7)) / 3
    assert math.isclose(f_star, 0.6, rel_tol=1e-9)

    half = fractional_kelly(p=0.7, b=3.0, fraction=0.5, cap=0.20)
    assert math.isclose(half, 0.20, rel_tol=1e-9)


def test_fractional_kelly_returns_nan_on_undefined_inputs():
    assert math.isnan(fractional_kelly(p=float("nan"), b=2.0))
    assert math.isnan(fractional_kelly(p=0.55, b=float("nan")))
    assert math.isnan(fractional_kelly(p=None, b=2.0))


def test_fractional_kelly_non_positive_payoff_returns_zero():
    assert fractional_kelly(p=0.6, b=0.0) == 0.0
    assert fractional_kelly(p=0.6, b=-1.0) == 0.0


def test_fractional_kelly_never_negative():
    """A losing edge (p*b < 1-p) must floor at 0.0, not go negative."""
    result = fractional_kelly(p=0.2, b=1.0, fraction=1.0, cap=1.0)
    assert result == 0.0


# =============================================================================
# estimate_win_rate_and_payoff: trade-history estimation
# =============================================================================
def _make_closed_trades(n_wins: int, n_losses: int, win_ret: float = 0.10, loss_ret: float = -0.05) -> pd.DataFrame:
    rows = []
    ts = pd.Timestamp("2024-01-01")
    for i in range(n_wins):
        entry = 100.0
        exit_p = entry * (1 + win_ret)
        rows.append({"entry_price": entry, "exit_price": exit_p, "side": "long",
                     "exit_ts": ts + pd.Timedelta(days=i)})
    for i in range(n_losses):
        entry = 100.0
        exit_p = entry * (1 + loss_ret)
        rows.append({"entry_price": entry, "exit_price": exit_p, "side": "long",
                     "exit_ts": ts + pd.Timedelta(days=n_wins + i)})
    return pd.DataFrame(rows)


def test_estimate_win_rate_and_payoff_happy_path():
    """20 wins @ +10%, 20 losses @ -5% -> p=0.5, b=2.0 (10/5), n=40."""
    df = _make_closed_trades(n_wins=20, n_losses=20, win_ret=0.10, loss_ret=-0.05)
    p, b, n = estimate_win_rate_and_payoff(df, lookback_trades=100)
    assert n == 40
    assert math.isclose(p, 0.5, rel_tol=1e-9)
    assert math.isclose(b, 2.0, rel_tol=1e-9)


def test_estimate_win_rate_and_payoff_respects_lookback_window():
    """60 trades available, lookback=30 -> only the most recent 30 are used."""
    df = _make_closed_trades(n_wins=50, n_losses=10, win_ret=0.10, loss_ret=-0.05)
    p, b, n = estimate_win_rate_and_payoff(df, lookback_trades=30)
    assert n == 30
    # The most recent 30 rows (by exit_ts) are the last 10 wins + all 10 losses... actually
    # the tail(30) of a 60-row frame (50 wins then 10 losses by construction) is the last
    # 20 wins + 10 losses.
    assert math.isclose(p, 20.0 / 30.0, rel_tol=1e-9)


def test_estimate_win_rate_and_payoff_insufficient_history_returns_nan():
    """Fewer than MIN_TRADES_REQUIRED (30) closed trades -> (NaN, NaN, n)."""
    df = _make_closed_trades(n_wins=10, n_losses=10)  # n=20 < 30
    p, b, n = estimate_win_rate_and_payoff(df)
    assert n == 20
    assert math.isnan(p)
    assert math.isnan(b)


def test_estimate_win_rate_and_payoff_no_losses_returns_nan_b():
    """All-winning sample (>=30 trades): p is well-defined but b is undefined."""
    df = _make_closed_trades(n_wins=30, n_losses=0, win_ret=0.10)
    p, b, n = estimate_win_rate_and_payoff(df)
    assert n == 30
    assert math.isclose(p, 1.0, rel_tol=1e-9)
    assert math.isnan(b)


def test_estimate_win_rate_and_payoff_near_zero_avg_loss_returns_nan_b():
    """Finding 31 regression: a near-zero (not bit-identical zero) average
    loss must be treated as degenerate via the repo's `< 1e-12` convention,
    not an exact `== 0.0` check -- which would let a near-zero-but-nonzero
    avg_loss through and explode the payoff ratio b (avg_win / avg_loss)."""
    df = _make_closed_trades(n_wins=20, n_losses=20, win_ret=0.10, loss_ret=-1e-15)
    p, b, n = estimate_win_rate_and_payoff(df, lookback_trades=100)
    assert n == 40
    assert math.isnan(b)


def test_estimate_win_rate_and_payoff_empty_returns_nan():
    p, b, n = estimate_win_rate_and_payoff(pd.DataFrame())
    assert n == 0
    assert math.isnan(p)
    assert math.isnan(b)


def test_estimate_win_rate_and_payoff_missing_columns_raises():
    with pytest.raises(ValueError, match="missing required columns"):
        estimate_win_rate_and_payoff(pd.DataFrame({"foo": [1, 2, 3]}))


def test_min_trades_required_constant_is_30():
    assert MIN_TRADES_REQUIRED == 30


# =============================================================================
# Poisoned rows: a bad entry price must never inflate Kelly to the cap
# =============================================================================
def _even_book(n: int = 40) -> pd.DataFrame:
    """n trades, p = 0.5, wins +2%, losses -10% -> b = 0.02 / 0.10 = 0.2.
    Full Kelly = (0.5 x 0.2 - 0.5) / 0.2 = -2.0 -> fractional Kelly 0.0."""
    rows = []
    ts = pd.Timestamp("2026-01-01")
    for i in range(n):
        win = i % 2 == 0
        rows.append({"entry_price": 100.0, "exit_price": 102.0 if win else 90.0,
                     "side": "long", "exit_ts": ts + pd.Timedelta(days=i), "strategy": "s"})
    return pd.DataFrame(rows)


def test_clean_even_book_sizes_zero():
    p, b, n = estimate_win_rate_and_payoff(_even_book())
    assert (p, n) == (0.5, 40)
    assert b == pytest.approx(0.2)
    assert fractional_kelly(p, b) == 0.0


@pytest.mark.parametrize("bad_entry", [0.0, -5.0, float("nan"), float("inf")])
def test_bad_entry_price_row_is_dropped_not_sized_at_cap(bad_entry):
    # The reported repro: one entry_price=0.0 made a +inf return, so b = inf
    # and fractional_kelly returned the 0.20 cap (min(cap, NaN) == cap).
    df = _even_book()
    df.loc[0, "entry_price"] = bad_entry  # row 0 was a win
    p, b, n = estimate_win_rate_and_payoff(df)
    assert n == 39  # the clean count, the one the MIN_TRADES gate sees
    assert p == pytest.approx(19 / 39)
    assert b == pytest.approx(0.2)
    assert fractional_kelly(p, b) == 0.0


def test_non_finite_exit_price_row_is_dropped():
    df = _even_book()
    df.loc[1, "exit_price"] = float("inf")
    _, b, n = estimate_win_rate_and_payoff(df)
    assert n == 39 and b == pytest.approx(0.2)


def test_dropping_bad_rows_below_min_trades_disables_kelly():
    df = _even_book(MIN_TRADES_REQUIRED)
    df.loc[0, "entry_price"] = 0.0
    p, b, n = estimate_win_rate_and_payoff(df)
    assert n == MIN_TRADES_REQUIRED - 1
    assert math.isnan(p) and math.isnan(b)


@pytest.mark.parametrize("b", [float("inf"), float("-inf")])
def test_fractional_kelly_non_finite_b_is_nan_not_cap(b):
    assert math.isnan(fractional_kelly(0.5, b))


def test_fractional_kelly_non_finite_p_is_nan():
    assert math.isnan(fractional_kelly(float("inf"), 2.0))


@pytest.fixture
def per_strategy_ids_are_model_evidence(monkeypatch):
    """Per-strategy Kelly reads model evidence only (since 2026-11-25:
    ``MODEL_TRADE_STRATEGIES`` allowlist and ``KELLY_SAMPLE_START_DATE`` cut,
    docs/known_issues/per_strategy_kelly_sample_bypassed_model_policy_2026_11.md).
    The bad-row / breakeven tests below run on the synthetic id ``"s"`` with
    no entry dates, so they allowlist it and lift the date cut."""
    from settings import settings

    monkeypatch.setattr(settings, "MODEL_TRADE_STRATEGIES", ["main_pipeline", "s"])
    monkeypatch.setattr(settings, "KELLY_SAMPLE_START_DATE", "")


def test_per_strategy_estimate_drops_bad_rows_and_recounts(per_strategy_ids_are_model_evidence):
    from sizing.kelly import estimate_win_rate_and_payoff_per_strategy

    df = _even_book()
    df.loc[0, "entry_price"] = 0.0

    class _Store:
        def closed_trades_df(self):
            return df

    p, b, n = estimate_win_rate_and_payoff_per_strategy(_Store(), "s", min_trades=30)
    assert n == 39
    assert b == pytest.approx(0.2)
    assert fractional_kelly(p, b) == 0.0


def test_bootstrap_and_per_strategy_returns_skip_bad_rows(per_strategy_ids_are_model_evidence):
    from sizing.kelly import _get_per_strategy_returns, bootstrap_kelly_confidence

    df = _even_book()
    df.loc[0, "entry_price"] = 0.0
    rets = _get_per_strategy_returns(df, "s")
    assert len(rets) == 39 and all(math.isfinite(r) for r in rets)
    low, mid, high = bootstrap_kelly_confidence(df)
    assert all(math.isfinite(x) for x in (low, mid, high))
    assert high < 0.20  # never pinned to the cap by an inf return


def test_strategy_engine_aggregate_path_never_sizes_a_poisoned_book_at_cap(monkeypatch):
    # End to end through StrategyEngine's global aggregate Kelly path.
    from settings import settings
    from strategy_engine import StrategyEngine

    df = _even_book()
    df.loc[0, "entry_price"] = 0.0
    df["strategy"] = "main_pipeline"  # the aggregate path reads model trades only
    df["entry_ts"] = pd.Timestamp("2026-11-18", tz="UTC")  # after KELLY_SAMPLE_START_DATE

    class _Store:
        def closed_trades_df(self):
            return df

    engine = StrategyEngine(transactions_store=_Store())
    weight, tag = engine._calculate_kelly_sizing(realized_vol=0.20)
    assert tag.startswith("aggregate_kelly_5th_pct(n=39,")
    assert weight == 0.0


# =============================================================================
# Breakeven convention (2026-11-23): ret == 0 counts in n, never as a loss for b
# =============================================================================
def _book_from_returns(returns, strategy="s", entry="2026-11-18"):
    ts = pd.Timestamp(entry, tz="UTC")
    return pd.DataFrame([
        {"entry_price": 100.0, "exit_price": 100.0 * (1 + r), "side": "long",
         "entry_ts": ts + pd.Timedelta(minutes=i), "exit_ts": ts + pd.Timedelta(days=1, minutes=i),
         "strategy": strategy, "symbol": "AAPL"}
        for i, r in enumerate(returns)
    ])


def test_breakeven_counts_in_n_but_not_as_a_loss_sample():
    # 15 wins +4%, 10 losses -2%, 10 breakevens.
    df = _book_from_returns([0.04] * 15 + [-0.02] * 10 + [0.0] * 10)
    p, b, n = estimate_win_rate_and_payoff(df)
    assert n == 35
    assert p == pytest.approx(15 / 35)  # a breakeven is a non-win
    assert b == pytest.approx(0.04 / 0.02)  # avg_loss from strictly negative returns only


def test_breakeven_only_losses_leave_b_undefined():
    df = _book_from_returns([0.04] * 20 + [0.0] * 15)
    p, b, n = estimate_win_rate_and_payoff(df)
    assert n == 35 and p == pytest.approx(20 / 35)
    assert math.isnan(b)


def test_per_strategy_estimate_uses_the_same_breakeven_convention(per_strategy_ids_are_model_evidence):
    from sizing.kelly import estimate_win_rate_and_payoff_per_strategy

    df = _book_from_returns([0.04] * 15 + [-0.02] * 10 + [0.0] * 10)

    class _Store:
        def closed_trades_df(self):
            return df

    p, b, n = estimate_win_rate_and_payoff_per_strategy(_Store(), "s", min_trades=30)
    assert (n, p, b) == (35, pytest.approx(15 / 35), pytest.approx(2.0))


def test_bootstrap_breakevens_are_not_loss_samples():
    import numpy as np
    from sizing.kelly import bootstrap_kelly_confidence

    # All non-wins are breakevens: no resample has a strict loss, so b is
    # undefined in every resample (sized 0) -- under the old `<= 0` rule the
    # zeros were "losses" with avg_loss 0, the same outcome by a wrong route.
    # With real losses present, zeros must not dilute avg_loss: the median
    # resample's b stays near 2.0, so k50 tracks fractional_kelly(15/35, 2.0).
    with_zeros = np.array([0.04] * 15 + [-0.02] * 10 + [0.0] * 10)
    _k5, k50, _ = bootstrap_kelly_confidence(with_zeros, 1000, 0.5, 0.20)
    diluted_b = 0.04 / (0.02 * 10 / 20)  # the old rule: zeros averaged into the losses
    assert k50 == pytest.approx(fractional_kelly(15 / 35, 2.0), abs=0.03)
    assert k50 < fractional_kelly(15 / 35, diluted_b)


# =============================================================================
# aggregate_kelly_lower_bound: the one production aggregate helper
# =============================================================================
from sizing.kelly import aggregate_kelly_lower_bound  # noqa: E402


@pytest.fixture
def _kelly_cut(monkeypatch):
    from settings import settings

    monkeypatch.setattr(settings, "KELLY_SAMPLE_START_DATE", "2026-11-17")
    monkeypatch.setattr(settings, "MODEL_TRADE_STRATEGIES", ["main_pipeline"])


def _profile_1116(n_wins, n_losses, entry="2026-11-18"):
    """The 2026-11-16 ledger profile: ~39% wins of +1%, losses of -8%."""
    return _book_from_returns([0.01] * n_wins + [-0.08] * n_losses, strategy="main_pipeline", entry=entry)


def test_lower_bound_n29_is_nan_and_n30_is_the_measured_zero(_kelly_cut):
    w29, n29, all29, tag29 = aggregate_kelly_lower_bound(_profile_1116(11, 18), fraction=0.5, cap=0.20)
    assert math.isnan(w29) and (n29, all29) == (29, 29)
    assert tag29 == "aggregate_kelly_insufficient(n=29,n_all=29)"

    w30, n30, all30, tag30 = aggregate_kelly_lower_bound(_profile_1116(12, 18), fraction=0.5, cap=0.20)
    assert w30 == 0.0 and (n30, all30) == (30, 30)  # a measured zero, not NaN
    assert tag30 == "aggregate_kelly_5th_pct(n=30,k5=0.0000,k50=0.0000)"


def test_lower_bound_is_below_the_point_estimate(_kelly_cut):
    import numpy as np
    from sizing.kelly import bootstrap_kelly_confidence

    df = _book_from_returns([0.10] * 18 + [-0.05] * 12, strategy="main_pipeline")
    w, n, _, tag = aggregate_kelly_lower_bound(df, fraction=0.5, cap=0.20)
    point = fractional_kelly(0.6, 2.0, 0.5, 0.20)
    k5, k50, _ = bootstrap_kelly_confidence(np.array([0.10] * 18 + [-0.05] * 12), 1000, 0.5, 0.20)
    assert w == pytest.approx(k5) and w < point
    assert tag == f"aggregate_kelly_5th_pct(n=30,k5={k5:.4f},k50={k50:.4f})"
    # Deterministic: same input, same answer.
    assert aggregate_kelly_lower_bound(df, fraction=0.5, cap=0.20)[0] == w


def test_lower_bound_date_cut_drops_old_trades_but_keeps_history_depth(_kelly_cut):
    old = _book_from_returns([0.10] * 18 + [-0.05] * 12, strategy="main_pipeline", entry="2026-11-10")
    new = _book_from_returns([0.10] * 5, strategy="main_pipeline", entry="2026-11-17")
    w, n_sample, n_all, tag = aggregate_kelly_lower_bound(pd.concat([old, new], ignore_index=True),
                                                          fraction=0.5, cap=0.20)
    assert math.isnan(w)
    assert (n_sample, n_all) == (5, 35)  # entered ON the cut date counts
    assert tag == "aggregate_kelly_insufficient(n=5,n_all=35)"


def test_lower_bound_empty_start_date_means_no_cut(monkeypatch, _kelly_cut):
    from settings import settings

    monkeypatch.setattr(settings, "KELLY_SAMPLE_START_DATE", "")
    old = _book_from_returns([0.10] * 18 + [-0.05] * 12, strategy="main_pipeline", entry="2026-01-02")
    w, n_sample, n_all, _ = aggregate_kelly_lower_bound(old, fraction=0.5, cap=0.20)
    assert (n_sample, n_all) == (30, 30) and w > 0


def test_lower_bound_allowlist_rejects_new_and_manual_ids(_kelly_cut):
    good = _book_from_returns([0.01] * 12 + [-0.08] * 17, strategy="main_pipeline")
    for sid in ("mcp-agent", "Manual Trade", "momentum-pilot", None):
        extra = _book_from_returns([0.10] * 40, strategy=sid)
        w, n_sample, n_all, _ = aggregate_kelly_lower_bound(
            pd.concat([good, extra], ignore_index=True), fraction=0.5, cap=0.20
        )
        assert math.isnan(w) and (n_sample, n_all) == (29, 29), sid


def test_lower_bound_drops_operator_excluded_trades(monkeypatch, _kelly_cut):
    import execution.model_trade_policy as mtp

    df = _profile_1116(12, 18)
    ruled_out = df.iloc[0]
    monkeypatch.setattr(mtp, "EXCLUDED_TRADES", {
        (999, ruled_out["symbol"], ruled_out["entry_ts"].isoformat()): "test: ruled out",
    })
    w, n_sample, n_all, _ = aggregate_kelly_lower_bound(df, fraction=0.5, cap=0.20)
    # The transactions ledger has its own ids: matched on (symbol, entry_ts).
    assert math.isnan(w) and (n_sample, n_all) == (29, 29)


def test_lower_bound_option_rows_never_count(_kelly_cut):
    df = _profile_1116(12, 18)
    df.loc[0, "symbol"] = "AAPL 2026-12-18 $200 C"
    w, n_sample, _, _ = aggregate_kelly_lower_bound(df, fraction=0.5, cap=0.20)
    assert math.isnan(w) and n_sample == 29


def test_lower_bound_undefined_payoff_is_nan_for_the_fallback(_kelly_cut):
    df = _book_from_returns([0.05] * 20 + [0.0] * 15, strategy="main_pipeline")  # no strict loss
    w, n_sample, n_all, tag = aggregate_kelly_lower_bound(df, fraction=0.5, cap=0.20)
    assert math.isnan(w) and (n_sample, n_all) == (35, 35)
    assert tag.startswith("aggregate_kelly_undefined_payoff(")


def test_lower_bound_uses_the_last_100_sample_trades(_kelly_cut):
    # 50 early losers, then 100 later trades with an edge: only the last 100 count.
    early = _book_from_returns([-0.08] * 50, strategy="main_pipeline", entry="2026-11-18")
    late = _book_from_returns([0.10] * 60 + [-0.05] * 40, strategy="main_pipeline", entry="2026-11-20")
    w, n_sample, n_all, _ = aggregate_kelly_lower_bound(
        pd.concat([early, late], ignore_index=True), fraction=0.5, cap=0.20
    )
    assert (n_sample, n_all) == (100, 150) and w > 0


@pytest.mark.parametrize("frame", [None, pd.DataFrame(), pd.DataFrame({"symbol": ["A"]}), "junk"])
def test_lower_bound_never_raises(frame, _kelly_cut):
    w, n_sample, n_all, tag = aggregate_kelly_lower_bound(frame, fraction=0.5, cap=0.20)
    assert math.isnan(w) and (n_sample, n_all) == (0, 0)
    assert tag.startswith("aggregate_kelly_insufficient(")


def test_strategy_engine_scale_in_counts_history_depth_not_the_cut(_kelly_cut):
    from sizing.vol_target import volatility_target_weight
    from strategy_engine import StrategyEngine

    old = _book_from_returns([0.10] * 18 + [-0.05] * 12, strategy="main_pipeline", entry="2026-11-10")

    class _Store:
        def closed_trades_df(self):
            return old

    weight, tag = StrategyEngine(transactions_store=_Store())._calculate_kelly_sizing(realized_vol=0.20)
    # 0 trades since the cut but 30 model trades of history: NOT a cold start.
    # The ramp runs on the fresh evidence (0/30), never a full vol-target weight
    # the old evidence never allowed (2026-11-23 review).
    assert tag == "vol_target_postcut_ramp(scalein=0.00,n=0,n_all=30)"
    assert weight == pytest.approx(0.0)


def test_strategy_engine_true_cold_start_still_ramps_on_history_depth(_kelly_cut):
    from sizing.vol_target import volatility_target_weight
    from strategy_engine import StrategyEngine

    old = _book_from_returns([0.10] * 9 + [-0.05] * 6, strategy="main_pipeline", entry="2026-11-10")

    class _Store:
        def closed_trades_df(self):
            return old

    weight, tag = StrategyEngine(transactions_store=_Store())._calculate_kelly_sizing(realized_vol=0.20)
    # vol-target 0.5 is capped at KELLY_CAP (0.20) before the ramp (2026-11-23).
    assert tag == "vol_target_fallback(scalein=0.50,n=15,kelly_cap)"
    assert weight == pytest.approx(
        0.5 * min(volatility_target_weight(0.20, target_vol=0.10, max_leverage=2.0), 0.20)
    )


def test_post_cutover_ramp_earns_size_with_fresh_trades(_kelly_cut):
    from sizing.kelly import post_cutover_scale_in

    assert post_cutover_scale_in(0, 29) is None          # true cold start
    assert post_cutover_scale_in(0, 30) == pytest.approx(0.0)
    assert post_cutover_scale_in(15, 45) == pytest.approx(0.5)
    assert post_cutover_scale_in(40, 45) is None         # full sample: caller's own fallback


@pytest.mark.parametrize("n_wins,expect_tag", [
    (11, "vol_target_fallback(scalein=0.97,n=29,kelly_cap)"),
    (12, "aggregate_kelly_5th_pct(n=30,k5=0.0000,k50=0.0000)"),
])
def test_strategy_engine_n29_to_n30_with_the_1116_profile(_kelly_cut, n_wins, expect_tag):
    from strategy_engine import StrategyEngine

    df = _profile_1116(n_wins, 18)

    class _Store:
        def closed_trades_df(self):
            return df

    weight, tag = StrategyEngine(transactions_store=_Store())._calculate_kelly_sizing(realized_vol=0.20)
    assert tag == expect_tag
    if n_wins == 12:
        # A measured zero; on the paper ledger the probe floor
        # (main_orchestrator, PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY) takes over.
        assert weight == 0.0
    else:
        assert weight > 0.0
