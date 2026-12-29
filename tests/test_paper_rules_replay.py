"""
tests/test_paper_rules_replay.py

PR C's position-level replay of the main_pipeline paper rules
(validation/paper_rules_replay.py) and its wiring in
scripts/refresh_validations.py:

* simulator rules on hand-built panels: BUY/RISK REDUCE thresholds, next-open
  execution, cash, gross cap, entry cap, sector cap (UNKNOWN capped), ATR stop,
  price-ratio guard, re-entry cooldown, kill switch / regime gate / NaN
  multiplier;
* regime inputs per variant (raw, calibrated, naive, none);
* the pre-registered V1 calibration choice;
* the V0X / V3RX 20-day run-up filter (pre-registered 2026-11-20): causal
  ROC_20 alignment (future-perturbation test), off == V0, the skip counters;
* active_span_metrics: the span from the first non-zero net return, None (never
  0.0) when unmeasurable, and a perturbation test on the span's start;
* registry entries and the family adapter (n_trials = 9, turnover 0.0);
* signal_replay_balanced_blend byte-identity against a verbatim copy of the
  pre-PR-C adapter, and the run-scoped panel memo.
"""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from tests.lookahead_check import verify_no_lookahead
from validation import paper_rules_replay as prr
from validation.metrics import sharpe_ratio
from validation.pit_hmm_regime import cal_column

SIZING = dict(vol_target=0.10, max_leverage=2.0, max_position_weight=1.0, max_portfolio_gross=2.0)


def _liquid_volume(tickers, first_date, last_date, *, force=False):
    return pd.DataFrame(100e6, index=pd.bdate_range("1998-01-01", "2030-12-31"), columns=list(tickers))


@pytest.fixture(autouse=True)
def _liquid_dollar_volume(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every name trades $100M a day, so these tests never open the bar store
    (the floor is tested in test_validation_liquidity_floor_capped_tier.py)."""
    import scripts.refresh_validations as rv

    monkeypatch.setattr(rv, "_load_dollar_volume", _liquid_volume)


class _ZeroCost:
    def calculate_cost(self, side, shares, price, order_type="market", market_cap=None):
        return {"total_dollars": 0.0}


def _market(scores: dict, n: int, *, opens=None, closes=None, vol=0.5, atr=1.0, sectors=None):
    idx = pd.bdate_range("2024-01-01", periods=n)
    tick = list(scores)
    sc = pd.DataFrame({t: scores[t] for t in tick}, index=idx, dtype=float)
    cl = pd.DataFrame({t: (closes or {}).get(t, [100.0] * n) for t in tick}, index=idx, dtype=float)
    op = pd.DataFrame({t: (opens or {}).get(t, list(cl[t])) for t in tick}, index=idx, dtype=float)
    return prr.ReplayMarket(
        scores=sc, open=op, close=cl,
        vol=pd.DataFrame(vol, index=idx, columns=tick),
        atr=pd.DataFrame(atr, index=idx, columns=tick),
        sectors=sectors or {t: "Tech" for t in tick},
    )


def _regime(idx, mult=1.0, block=False, kill=False):
    return prr.RegimeInputs(
        multiplier=pd.Series(mult, index=idx, dtype=float),
        block=pd.Series(block, index=idx, dtype=bool),
        kill=pd.Series(kill, index=idx, dtype=bool),
    )


def _sim(market, spec=None, regime=None, **kw):
    spec = spec or prr.VARIANTS["NONE"]
    regime = regime or _regime(market.scores.index)
    cost_model = kw.pop("cost_model", _ZeroCost())
    return prr.simulate_paper_rules(market, regime, spec, cost_model=cost_model, **{**SIZING, **kw})


class TestEntryExit:
    def test_buy_threshold_is_55_and_fills_at_next_open(self):
        n = 6
        m = _market({"A": [54.49] * n, "B": [50, 55.0, 50, 50, 50, 50]}, n,
                    opens={"B": [100, 100, 101, 102, 103, 104]})
        sim = _sim(m)
        assert sim.counters["entries"] == 1
        assert sim.daily["entries"].tolist() == [0, 0, 1, 0, 0, 0]
        # vol 0.5 -> 0.10/0.5 = 0.2 weight, gross 0.4 < 2.0 -> unscaled; bought
        # at the 101 open, marked at the 100 close.
        held = 0.2 * 100 / 101
        assert sim.daily["exposure"].iloc[2] == pytest.approx(held / (0.8 + held), rel=1e-12)
        assert sim.trades == [] and sim.daily["n_positions"].iloc[2] == 1

    def test_no_same_bar_lookahead(self):
        # The decision day's own close-to-close move is never earned.
        n = 5
        closes = {"A": [100, 150, 150, 150, 150]}
        m = _market({"A": [50, 60, 50, 50, 50]}, n, closes=closes, opens={"A": [100, 150, 150, 150, 150]})
        sim = _sim(m)
        assert sim.returns.iloc[1] == 0.0  # signal day: no position yet
        assert sim.returns.iloc[2] == 0.0  # filled at 150, closed at 150

    def test_open_to_close_gain_on_fill_day_is_earned(self):
        n = 4
        m = _market({"A": [60, 50, 50, 50]}, n, closes={"A": [100, 110, 110, 110]},
                    opens={"A": [100, 100, 110, 110]})
        sim = _sim(m)
        w = 0.10 / 0.5
        assert sim.returns.iloc[1] == pytest.approx(w * 0.10, rel=1e-12)

    def test_risk_reduce_below_35_exits_next_open_and_35_holds(self):
        n = 8
        m = _market({"A": [60, 50, 35.0, 50, 34.49, 50, 50, 50]}, n)
        sim = _sim(m)
        assert sim.counters["exits_risk_reduce"] == 1
        assert sim.trades[0]["exit_date"] == m.scores.index[5]
        assert sim.trades[0]["entry_date"] == m.scores.index[1]
        assert sim.daily["n_positions"].tolist() == [0, 1, 1, 1, 1, 0, 0, 0]

    def test_scores_are_rounded_like_live_before_the_thresholds(self):
        # strategy_engine: final_score = int(round(raw)); 54.5 -> 54 (half to
        # even), 54.51 -> 55 (BUY), 34.99 -> 35 (HOLD), 34.5 -> 34 (RISK REDUCE).
        assert prr.rounded_scores(np.array([54.5, 54.51, 34.99, 34.5, 55.5, np.nan])).tolist()[:5] == \
            [54.0, 55.0, 35.0, 34.0, 56.0]
        for x in (54.5, 54.51, 34.99, 34.5, 55.5, 0.5, 1.5, 74.5):
            assert prr.rounded_scores(np.array([x]))[0] == int(round(x))
        n = 5
        no = _sim(_market({"A": [54.5] * n}, n))
        yes = _sim(_market({"A": [50, 54.51, 50, 50, 50]}, n))
        assert no.counters["entries"] == 0 and yes.counters["entries"] == 1
        hold = _sim(_market({"A": [60, 34.99, 34.99, 50, 50]}, n))
        cut = _sim(_market({"A": [60, 34.5, 50, 50, 50]}, n))
        assert hold.counters["exits_risk_reduce"] == 0 and cut.counters["exits_risk_reduce"] == 1

    def test_portfolio_heat_blocks_new_entries(self):
        n = 6
        closes = {"A": [100, 100, 100, 80, 80, 80], "B": [100] * n}
        m = _market({"A": [60, 50, 50, 50, 50, 50], "B": [50, 50, 50, 60, 50, 50]}, n,
                    closes=closes, opens=closes, vol=0.2)  # weight 0.5; A -20% -> heat 10k/90k
        blocked = _sim(m, max_portfolio_heat=0.06)
        allowed = _sim(m, max_portfolio_heat=0.50)
        assert blocked.counters["blocked_heat_days"] > 0
        assert blocked.counters["entries"] == 1 and allowed.counters["entries"] == 2
        assert blocked.daily["heat"].iloc[3] == pytest.approx(10_000 / 90_000, rel=1e-9)

    def test_daily_loss_limit_blocks_entries_decided_that_day(self):
        n = 5
        closes = {"A": [100, 100, 100, 95, 95], "B": [100] * n}
        opens = {"A": [100, 100, 100, 100, 95], "B": [100] * n}
        m = _market({"A": [60, 50, 50, 50, 50], "B": [50, 50, 50, 60, 50]}, n,
                    closes=closes, opens=opens, vol=0.2)
        blocked = _sim(m, daily_loss_limit_pct=0.02)  # day 3: half the book -5% -> -2.5%
        assert blocked.counters["blocked_daily_loss_days"] == 1
        assert blocked.counters["entries"] == 1
        assert _sim(m, daily_loss_limit_pct=0.10).counters["entries"] == 2

    def test_held_names_whose_data_ends_are_counted(self):
        n = 5
        m = _market({"A": [60, 50, np.nan, np.nan, np.nan]}, n)
        sim = _sim(m)
        assert sim.counters["held_score_missing_position_days"] == 2
        assert sim.counters["held_at_end_score_missing"] == 1
        assert sim.daily["n_positions"].iloc[-1] == 1

    def test_buy_signal_rate_is_reported(self):
        n = 3
        m = _market({"A": [60, 60, 60], "B": [50, 56, 54.4], "C": [np.nan, 55, 70]}, n)
        sim = _sim(m)
        assert sim.daily["buy_signals"].tolist() == [1, 3, 2]
        assert sim.daily["scored"].tolist() == [2, 3, 3]
        d = prr.trading_diagnostics(sim)
        assert d["buy_signals_per_day_max"] == 3

    def test_held_symbol_is_not_bought_again(self):
        n = 6
        m = _market({"A": [60] * n}, n)
        assert _sim(m).counters["entries"] == 1

    def test_cash_constraint_rejects_buys_beyond_cash(self):
        n = 3
        # vol 0.05 -> weight 2.0 clamped to MAX_POSITION_WEIGHT 1.0; two names
        # gross 2.0 (not scaled); the second buy finds no cash.
        m = _market({"A": [60, 50, 50], "B": [60, 50, 50]}, n, vol=0.05)
        sim = _sim(m)
        assert sim.counters["entries"] == 1
        assert sim.counters["rejected_cash"] == 1

    def test_gross_cap_scales_every_weight_uniformly(self):
        n = 3
        m = _market({t: [60, 50, 50] for t in "ABCD"}, n, vol=0.2)  # 0.5 each, gross 2.0
        sim = _sim(m, max_portfolio_gross=1.0)  # scale 0.5 -> 0.25 each
        assert sim.counters["entries"] == 4
        assert sim.daily["exposure"].iloc[1] == pytest.approx(1.0, rel=1e-9)

    def test_costs_are_charged_per_fill(self):
        from execution.cost_model import TieredCostModel

        n = 4
        m = _market({"A": [60, 50, 30, 50]}, n)
        sim = prr.simulate_paper_rules(m, _regime(m.scores.index), prr.VARIANTS["NONE"],
                                       cost_model=TieredCostModel(), **SIZING)
        assert sim.daily["equity"].iloc[-1] < 100_000.0  # flat prices: only fees moved equity


class TestRegimeBlocks:
    def test_kill_switch_block_and_nan_multiplier_stop_entries(self):
        n = 4
        idx = pd.bdate_range("2024-01-01", periods=n)
        m = _market({"A": [60] * n}, n)
        assert _sim(m, regime=_regime(idx, kill=True)).counters["entries"] == 0
        assert _sim(m, regime=_regime(idx, block=True)).counters["entries"] == 0
        assert _sim(m, regime=_regime(idx, mult=np.nan)).counters["entries"] == 0
        assert _sim(m, regime=_regime(idx, mult=0.0)).counters["entries"] == 0

    def test_multiplier_scales_weight(self):
        n = 3
        idx = pd.bdate_range("2024-01-01", periods=n)
        m = _market({"A": [60, 50, 50]}, n)
        sim = _sim(m, regime=_regime(idx, mult=0.5))
        assert sim.daily["exposure"].iloc[1] == pytest.approx(0.1, rel=1e-9)

    def test_blocks_do_not_force_exits(self):
        n = 5
        idx = pd.bdate_range("2024-01-01", periods=n)
        m = _market({"A": [60, 50, 50, 50, 50]}, n)
        block = pd.Series([False, True, True, True, True], index=idx)
        reg = prr.RegimeInputs(multiplier=pd.Series(1.0, index=idx), block=block,
                               kill=pd.Series(True, index=idx).where(block, False))
        sim = _sim(m, regime=reg)
        assert sim.daily["n_positions"].iloc[-1] == 1


class TestCaps:
    def test_entry_cap_three_ranked_by_weight_then_neutral_hash(self):
        n = 3
        vols = {"A": 0.5, "B": 0.4, "C": 0.3, "D": 0.6, "E": 0.25}
        m = _market({t: [60, 50, 50] for t in vols}, n, sectors={t: t for t in vols})
        m.vol = pd.DataFrame({t: [v] * n for t, v in vols.items()}, index=m.scores.index)
        sim = _sim(m, spec=prr.VARIANTS["V2"])
        assert sim.counters["entries"] == 3
        assert sim.counters["skipped_entry_cap"] == 2
        held = {sim.daily.index[1]}  # entries land on day 1
        assert sim.daily.loc[list(held), "entries"].iloc[0] == 3
        # highest weights = lowest vol: E (0.25), C (0.3), B (0.4)
        exposure = sim.daily["exposure"].iloc[1]
        assert exposure == pytest.approx(0.10 / 0.25 + 0.10 / 0.3 + 0.10 / 0.4, rel=1e-9)

    def test_sector_cap_counts_positions_whose_exit_is_queued_this_cycle(self):
        # Live builds the sector counts from open positions at cycle start, so
        # a Tech name exiting this cycle still occupies its slot.
        n = 5
        m = _market({"A": [60, 50, 30, 50, 50], "B": [60, 50, 50, 50, 50], "C": [50, 50, 60, 50, 50]}, n,
                    vol=2.0, sectors={"A": "Tech", "B": "Tech", "C": "Tech"})
        spec = prr.VariantSpec("X", "x", "none", sector_cap=2)
        sim = _sim(m, spec=spec)
        assert sim.counters["exits_risk_reduce"] == 1
        assert sim.counters["skipped_sector_cap"] == 1  # C, on the day A exits
        assert sim.daily["entries"].iloc[3] == 0

    def test_sector_cap_two_with_unknown_as_capped_bucket(self):
        n = 3
        names = ["A", "B", "C", "D", "E", "F"]
        sectors = {"A": "Tech", "B": "Tech", "C": "Tech", "D": None, "E": float("nan"), "F": "n/a"}
        m = _market({t: [60, 50, 50] for t in names}, n, vol=2.0, sectors=sectors)
        spec = prr.VariantSpec("X", "x", "none", sector_cap=2)
        sim = _sim(m, spec=spec)
        assert sim.counters["entries"] == 4  # 2 Tech + 2 UNKNOWN
        assert sim.counters["skipped_sector_cap"] == 2

    def test_neutral_tiebreak_is_deterministic_and_symbol_neutral(self):
        d = pd.Timestamp("2024-01-02")
        assert prr.neutral_tiebreak(d, "aapl") == prr.neutral_tiebreak(d, "AAPL")
        assert prr.neutral_tiebreak(d, "AAPL") != prr.neutral_tiebreak(d + pd.Timedelta(days=1), "AAPL")

    def test_sector_buckets_and_stop_guard_are_pr_bs_own(self):
        from execution import paper_entry_rules as per

        assert prr.normalize_sector is per.normalize_sector
        assert (prr.STOP_MIN_PRICE_RATIO, prr.STOP_MAX_PRICE_RATIO) == (per.STOP_MIN_PRICE_RATIO,
                                                                         per.STOP_MAX_PRICE_RATIO)
        for raw in (None, float("nan"), "", "Unknown", True):
            assert prr.normalize_sector(raw) == prr.UNKNOWN_SECTOR
        assert prr.normalize_sector(" Energy ") == "Energy"

    def test_tiebreak_key_matches_pr_b_for_the_same_et_date(self):
        from datetime import datetime, timezone

        from execution import paper_entry_rules as per

        noon_et_in_utc = datetime(2024, 1, 2, 17, 0, tzinfo=timezone.utc)
        assert prr.neutral_tiebreak(pd.Timestamp("2024-01-02"), "msft") == per.neutral_tiebreak("MSFT", noon_et_in_utc)


class TestAtrStop:
    def _stop_market(self, closes_after):
        n = 3 + len(closes_after)
        closes = [100, 100, 100] + closes_after
        return _market({"A": [60, 50] + [50] * (n - 2)}, n, closes={"A": closes},
                       opens={"A": closes}, atr=4.0)

    def test_stop_fires_at_entry_minus_2_5_atr_and_exits_next_open(self):
        m = self._stop_market([95, 90.0, 90, 90])  # entry 100, stop at 100 - 10 = 90
        sim = _sim(m, spec=prr.VARIANTS["V3"])
        assert sim.counters["exits_stop_atr"] == 1
        assert sim.trades[0]["reason"] == "stop_atr"
        assert sim.trades[0]["exit_date"] == m.scores.index[5]

    def test_no_stop_above_the_level_or_without_the_flag(self):
        m = self._stop_market([95, 90.01, 91, 92])
        assert _sim(m, spec=prr.VARIANTS["V3"]).counters["exits_stop_atr"] == 0
        m2 = self._stop_market([95, 80, 80, 80])
        assert _sim(m2, spec=prr.VARIANTS["V2"]).counters["exits_stop_atr"] == 0

    def test_implausible_price_ratio_skips_the_stop(self):
        m = self._stop_market([49.0, 49.0, 49.0])  # ratio 0.49 < 0.5
        sim = _sim(m, spec=prr.VARIANTS["V3"])
        assert sim.counters["exits_stop_atr"] == 0
        assert sim.counters["stop_skipped_price_ratio"] > 0

    def test_missing_atr_means_no_stop(self):
        m = self._stop_market([80, 80, 80])
        m.atr = m.atr * np.nan
        sim = _sim(m, spec=prr.VARIANTS["V3"])
        assert sim.counters["exits_stop_atr"] == 0
        assert sim.counters["stop_skipped_no_atr"] > 0

    def test_cooldown_blocks_reentry_for_five_calendar_days(self):
        n = 14
        closes = [100, 100, 100, 80] + [100] * (n - 4)
        m = _market({"A": [60] * n}, n, closes={"A": closes}, opens={"A": closes}, atr=4.0)
        sim = _sim(m, spec=prr.VARIANTS["V3"])
        stop = [t for t in sim.trades if t["reason"] == "stop_atr"][0]
        reentries = sim.daily.index[(sim.daily["entries"] > 0) & (sim.daily.index > stop["exit_date"])]
        assert len(reentries) >= 1
        assert (reentries[0] - stop["exit_date"]).days > prr.STOP_REENTRY_COOLDOWN_DAYS
        assert sim.counters["skipped_cooldown"] > 0


class TestRunupFilter:
    """V0X / V3RX (pre-registered 2026-11-20): skip a BUY whose 20-day run-up
    (the live dashboard's ROC_20 on the decision row) is above the ceiling."""

    @staticmethod
    def _slice(m, k):
        """The market's first ``k`` dates, keeping the run-up frame that was
        computed on the FULL close history (so a future close could only
        reach the past through it)."""
        return prr.ReplayMarket(
            scores=m.scores.iloc[:k], open=m.open.iloc[:k], close=m.close.iloc[:k],
            vol=m.vol.iloc[:k], atr=m.atr.iloc[:k], sectors=dict(m.sectors),
            runup_20d=m.runup_20d.iloc[:k],
        )

    @staticmethod
    def _random_market(seed=7, n=70, tickers=("A", "B", "C", "D", "E", "F")):
        rng = np.random.RandomState(seed)
        closes = {t: list(100.0 * np.exp(np.cumsum(rng.normal(0.004, 0.03, n)))) for t in tickers}
        scores = {t: list(rng.uniform(40.0, 80.0, n)) for t in tickers}
        sectors = {t: ("Tech" if k % 2 else "Energy") for k, t in enumerate(tickers)}
        return _market(scores, n, closes=closes, opens=closes, sectors=sectors)

    def test_runup_is_the_live_roc20_on_the_decision_row(self):
        n = 30
        c = pd.Series(100.0 * np.exp(np.cumsum(np.random.RandomState(1).normal(0, 0.02, n))),
                      index=pd.bdate_range("2024-01-01", periods=n))
        r = prr.compute_runup_20d(pd.DataFrame({"A": c}))["A"]
        live = c.shift(1) / c.shift(21) - 1.0  # processing_engine.py's ROC_20, verbatim
        pd.testing.assert_series_equal(r, live, check_names=False, check_exact=True)
        assert r.iloc[:21].isna().all() and r.iloc[21:].notna().all()
        assert r.iloc[25] == c.iloc[24] / c.iloc[4] - 1.0

    def test_runup_uses_each_tickers_own_rows(self):
        idx = pd.bdate_range("2024-01-01", periods=30)
        c = pd.Series(np.arange(100.0, 130.0), index=idx)
        gapped = c.copy()
        gapped.iloc[10] = np.nan  # a missing bar: live has no row for it
        r = prr.compute_runup_20d(pd.DataFrame({"A": gapped}))["A"]
        own = gapped.dropna()
        expect = (own.shift(1) / own.shift(21) - 1.0).reindex(idx)
        pd.testing.assert_series_equal(r, expect, check_names=False, check_exact=True)
        assert np.isnan(r.iloc[10])

    def test_future_closes_cannot_change_day_i_runup_decisions_or_skips(self):
        base = self._random_market()
        dates = base.scores.index
        i = 45
        mutated_close = base.close.copy()
        rng = np.random.RandomState(99)
        tail = mutated_close.iloc[i + 1:]
        mutated_close.iloc[i + 1:] = tail * rng.uniform(0.5, 1.8, tail.shape)
        pert = prr.ReplayMarket(scores=base.scores, open=base.open, close=mutated_close, vol=base.vol,
                                atr=base.atr, sectors=dict(base.sectors))
        # The run-up through day i is bit-identical; after it, it moved.
        pd.testing.assert_frame_equal(base.runup_20d.iloc[: i + 1], pert.runup_20d.iloc[: i + 1],
                                      check_exact=True)
        assert not base.runup_20d.iloc[i + 2:].equals(pert.runup_20d.iloc[i + 2:])
        # Decisions taken at day i's close fill at day i+1's open (opens are
        # untouched): the replay through day i, the day-i decisions (the
        # fills on i+1) and every skip counter are identical. Only day i+1's
        # close mark may differ, since that close was perturbed.
        spec = prr.VARIANTS["V0X"]
        a = _sim(self._slice(base, i + 2), spec=spec)
        b = _sim(self._slice(pert, i + 2), spec=spec)
        pd.testing.assert_frame_equal(a.daily.iloc[: i + 1], b.daily.iloc[: i + 1], check_exact=True)
        pd.testing.assert_series_equal(a.daily["entries"], b.daily["entries"], check_exact=True)
        assert a.counters == b.counters and a.trades == b.trades
        assert a.counters["skipped_runup"] > 0 and a.counters["entries"] > 0  # the filter binds
        # The full-length runs agree on every row through day i and on the
        # entries filled at i+1's open.
        fa, fb = _sim(base, spec=spec), _sim(pert, spec=spec)
        pd.testing.assert_frame_equal(fa.daily.loc[: dates[i]], fb.daily.loc[: dates[i]], check_exact=True)
        assert fa.daily["entries"].iloc[i + 1] == fb.daily["entries"].iloc[i + 1]

    def test_off_is_identical_to_v0_and_never_reads_the_runup(self):
        from dataclasses import replace

        m = self._random_market(seed=3)
        assert prr.VARIANTS["V0"].max_runup_20d == 0.0
        v0 = _sim(m, spec=prr.VARIANTS["V0"])
        off = _sim(m, spec=replace(prr.VARIANTS["V0X"], key="V0OFF", max_runup_20d=0.0))
        blind = prr.ReplayMarket(scores=m.scores, open=m.open, close=m.close, vol=m.vol, atr=m.atr,
                                 sectors=dict(m.sectors), runup_20d=m.runup_20d * np.nan)
        v0_blind = _sim(blind, spec=prr.VARIANTS["V0"])
        for other in (off, v0_blind):
            pd.testing.assert_series_equal(v0.returns, other.returns, check_exact=True)
            pd.testing.assert_frame_equal(v0.daily, other.daily, check_exact=True)
            assert v0.trades == other.trades and v0.counters == other.counters
        assert v0.counters["skipped_runup"] == v0.counters["skipped_runup_unavailable"] == 0
        on = _sim(m, spec=prr.VARIANTS["V0X"])
        assert on.counters["skipped_runup"] > 0
        assert not on.returns.equals(v0.returns)

    def _counter_market(self):
        n = 24
        closes = {"A": [100.0] * n,                    # run-up 0 -> passes
                  "B": [100.0] * 20 + [200.0] * 4,     # run-up 1.0 -> skipped
                  "C": [100.0] * 20 + [125.0] * 4}     # run-up exactly 0.25 -> passes (equal)
        return _market({t: [60.0] * n for t in closes}, n, closes=closes, opens=closes)

    def test_counters_above_equal_and_unavailable(self):
        from dataclasses import replace

        m = self._counter_market()
        # Rows 0..20 have fewer than 21 earlier closes: NaN, never read as 0.
        assert m.runup_20d.iloc[:21].isna().all().all()
        assert m.runup_20d.iloc[21].tolist() == [0.0, 1.0, 0.25]
        spec = replace(prr.VARIANTS["V0X"], max_runup_20d=0.25)
        sim = _sim(m, spec=spec)
        assert sim.counters["skipped_runup_unavailable"] == 3 * 21
        assert sim.counters["skipped_runup"] == 2  # B at rows 21 and 22
        assert sim.counters["entries"] == 2  # A and C (C at exactly the ceiling)
        assert sim.daily["entries"].iloc[22] == 2
        off = _sim(m, spec=prr.VARIANTS["V0"])
        assert off.counters["skipped_runup"] == off.counters["skipped_runup_unavailable"] == 0
        assert off.counters["entries"] == 3 and off.daily["entries"].iloc[1] == 3

    def test_a_filtered_buy_takes_no_entry_cap_slot(self):
        from dataclasses import replace

        m = self._counter_market()
        spec = replace(prr.VARIANTS["V3RX"], max_runup_20d=0.25, entry_cap=1, sector_cap=0,
                       atr_stop_multiple=0.0, cooldown_days=0)
        sim = _sim(m, spec=spec)
        # B never reaches the cap queue: only one of A / C is turned away.
        assert sim.daily["entries"].iloc[22] == 1
        assert sim.counters["skipped_entry_cap"] == 1
        assert sim.counters["skipped_runup"] == 2

    def test_infinite_runup_is_unavailable_and_bad_ceilings_raise(self):
        from dataclasses import replace

        m = self._counter_market()
        r = m.runup_20d.copy()
        r["A"] = np.inf
        m_inf = prr.ReplayMarket(scores=m.scores, open=m.open, close=m.close, vol=m.vol, atr=m.atr,
                                 sectors=dict(m.sectors), runup_20d=r)
        sim = _sim(m_inf, spec=replace(prr.VARIANTS["V0X"], max_runup_20d=0.25))
        assert sim.counters["entries"] == 1  # only C; A's infinite run-up is unmeasured
        assert sim.counters["skipped_runup_unavailable"] == 3 * 21 + 2
        for bad in (-0.1, float("nan"), float("inf")):
            with pytest.raises(ValueError, match="max_runup_20d"):
                _sim(m, spec=replace(prr.VARIANTS["V0X"], max_runup_20d=bad))

    def test_v0x_v3rx_v3x_are_v0_v3r_v3_plus_the_pre_declared_ceiling(self):
        from dataclasses import replace

        assert prr.MAX_RUNUP_20D == 0.10
        for new, old in (("V0X", "V0"), ("V3RX", "V3R"), ("V3X", "V3")):
            spec = prr.VARIANTS[new]
            assert spec.max_runup_20d == 0.10
            assert replace(spec, key=old, strategy_id=prr.VARIANTS[old].strategy_id, max_runup_20d=0.0,
                           description=prr.VARIANTS[old].description) == prr.VARIANTS[old]
        assert all(prr.VARIANTS[k].max_runup_20d == 0.0 for k in prr.VARIANTS if k not in ("V0X", "V3RX", "V3X"))
        assert prr.VARIANTS["V3X"].regime == "calibrated"  # the live defaults since #1249


class TestRegimeInputs:
    def _dtos(self, idx, **kw):
        from dto_models import MacroEconomicDTO

        base = dict(yield_curve_10y_2y=1.0, high_yield_oas=3.0, inflation_rate=2.0,
                    sahm_rule_indicator=0.0, vix_value=15.0)
        base.update(kw)
        return {d: MacroEconomicDTO(**base) for d in idx}

    def _pit(self, idx, raw, risk_score):
        f = pd.DataFrame(index=idx)
        f["status"] = "ok"
        f["raw_risk_on"] = raw
        f["raw_label"] = "bull"
        f[cal_column(5.0, 1, "risk_on")] = [None if r is None else 1 - r for r in risk_score]
        f[cal_column(5.0, 1, "risk_score")] = risk_score
        f[cal_column(5.0, 1, "label")] = "bull"
        return f

    def test_raw_blocks_when_risk_off_above_threshold(self):
        idx = pd.bdate_range("2024-01-01", periods=4)
        pit = self._pit(idx, [0.9, 0.21, 0.19, np.nan], [0.1, 0.1, 0.1, 0.1])
        r = prr.regime_inputs(prr.VARIANTS["V0"], idx, macro_dtos=self._dtos(idx),
                              block_threshold=0.8, pit=pit, macro_lag_sessions=0)
        assert r.block.tolist() == [False, False, True, False]  # NaN reading: gate passes
        assert np.isnan(r.multiplier.iloc[3])
        assert r.multiplier.iloc[0] == 0.9

    def test_calibrated_uses_the_cell_and_none_is_unmeasured(self):
        idx = pd.bdate_range("2024-01-01", periods=3)
        pit = self._pit(idx, [0.0, 0.0, 0.0], [0.5, 0.85, None])
        r = prr.regime_inputs(prr.VARIANTS["V1"], idx, macro_dtos=self._dtos(idx),
                              block_threshold=0.8, pit=pit, cell=(5.0, 1), macro_lag_sessions=0)
        assert r.block.tolist() == [False, True, False]
        assert r.multiplier.iloc[0] == 0.5 and np.isnan(r.multiplier.iloc[2])
        with pytest.raises(ValueError):
            prr.regime_inputs(prr.VARIANTS["V1"], idx, macro_dtos=self._dtos(idx), block_threshold=0.8, pit=pit)

    def test_kill_switch_uses_the_variants_reading_for_recession_agreement(self):
        idx = pd.bdate_range("2024-01-01", periods=2)
        # RECESSION (inverted curve + OAS 7); Sahm 0.35 and VIX 27 are below the
        # base kill levels (0.5 / 30) but above the agreed ones (0.3 / 25).
        dtos = self._dtos(idx, yield_curve_10y_2y=-0.5, high_yield_oas=7.0, sahm_rule_indicator=0.35,
                          vix_value=27.0)
        pit = self._pit(idx, [0.9, 0.1], [0.1, 0.1])
        r = prr.regime_inputs(prr.VARIANTS["V0"], idx, macro_dtos=dtos, block_threshold=0.99, pit=pit,
                              macro_lag_sessions=0)
        assert r.kill.tolist() == [False, True]  # agreement fires only at risk-off 0.9
        none = prr.regime_inputs(prr.VARIANTS["NONE"], idx, macro_dtos=dtos, block_threshold=0.8,
                                 macro_lag_sessions=0)
        assert none.kill.tolist() == [False, False]

    def test_missing_dto_kills(self):
        idx = pd.bdate_range("2024-01-01", periods=2)
        r = prr.regime_inputs(prr.VARIANTS["NONE"], idx, macro_dtos={}, block_threshold=0.8)
        assert r.kill.all()

    def test_naive_gate(self):
        idx = pd.bdate_range("2023-01-02", periods=230)
        spy = pd.Series(np.linspace(100, 200, 230), index=idx)
        vix = pd.Series(20.0, index=idx)
        vix.iloc[-3] = 26.0
        r = prr.regime_inputs(prr.VARIANTS["N"], idx, macro_dtos=self._dtos(idx), block_threshold=0.8,
                              spy_close=spy, vix=vix, macro_lag_sessions=0)
        assert r.block.iloc[:199].all()  # no SMA200 yet: blocked (fail closed)
        assert not r.block.iloc[205]
        assert r.block.iloc[-3] and not r.block.iloc[-1]
        assert (r.multiplier == 1.0).all()
        no_vix = prr.regime_inputs(prr.VARIANTS["N"], idx, macro_dtos=self._dtos(idx), block_threshold=0.8,
                                   spy_close=spy, vix=pd.Series(dtype=float))
        assert no_vix.block.all()

    def test_macro_lag_shifts_the_kill_switch_dto_and_the_naive_vix(self):
        from dto_models import MacroEconomicDTO

        idx = pd.bdate_range("2023-01-02", periods=230)
        calm = dict(yield_curve_10y_2y=1.0, high_yield_oas=3.0, inflation_rate=2.0,
                    sahm_rule_indicator=0.0, vix_value=15.0)
        dtos = {d: MacroEconomicDTO(**calm) for d in idx}
        dtos[idx[-2]] = MacroEconomicDTO(**{**calm, "vix_value": 40.0})  # kill on that date
        lag0 = prr.regime_inputs(prr.VARIANTS["NONE"], idx, macro_dtos=dtos, block_threshold=0.8,
                                 macro_lag_sessions=0)
        lag1 = prr.regime_inputs(prr.VARIANTS["NONE"], idx, macro_dtos=dtos, block_threshold=0.8)
        assert lag0.kill.iloc[-2] and not lag0.kill.iloc[-1]
        assert not lag1.kill.iloc[-2] and lag1.kill.iloc[-1]  # default lag: one session
        assert lag1.kill.iloc[0]  # no DTO one session before the first date: fail closed

        spy = pd.Series(np.linspace(100, 200, 230), index=idx)
        vix = pd.Series(20.0, index=idx)
        vix.iloc[-1] = 30.0  # only today's VIX is high
        n0 = prr.regime_inputs(prr.VARIANTS["N"], idx, macro_dtos=dtos, block_threshold=0.8,
                               spy_close=spy, vix=vix, macro_lag_sessions=0)
        n1 = prr.regime_inputs(prr.VARIANTS["N"], idx, macro_dtos=dtos, block_threshold=0.8,
                               spy_close=spy, vix=vix, macro_lag_sessions=1)
        assert n0.block.iloc[-1] and not n1.block.iloc[-1]

    def test_lagged_sessions(self):
        cal = pd.bdate_range("2024-01-01", periods=5)
        out = prr.lagged_sessions(pd.DatetimeIndex([cal[0], cal[3], cal[4] + pd.Timedelta(days=1)]), cal, 1)
        assert pd.isna(out[0]) and out[1] == cal[2] and out[2] == cal[3]


class TestCalibrationChoice:
    def _setup(self):
        idx = pd.bdate_range("2023-01-02", "2025-06-30")
        rng = np.random.RandomState(4)
        n = len(idx)
        stress = (np.arange(n) // 40) % 3 == 2
        rets = np.where(stress, rng.normal(-0.004, 0.025, n), rng.normal(0.001, 0.006, n))
        spy = pd.Series(100 * np.cumprod(1 + rets), index=idx)
        fwd = prr.forward_max_drawdown(spy)
        good = fwd.rank(pct=True).fillna(0.5).clip(0, 1)  # monotone with outcome
        bad = 1.0 - good                                    # anti-monotone
        pit = pd.DataFrame(index=idx)
        pit["status"] = "ok"
        for (t, k), rs in (((1.0, 1), bad), ((5.0, 1), good), ((20.0, 1), good)):
            pit[cal_column(t, k, "risk_score")] = rs
            pit[cal_column(t, k, "ambiguous")] = False
        return spy, pit

    def test_picks_the_monotone_cell_tie_breaks_smallest_t(self):
        spy, pit = self._setup()
        res = prr.select_calibration_cell(pit, spy, [(20.0, 1), (5.0, 1), (1.0, 1)])
        assert res["selected"] == {"T": 5.0, "k": 1}
        by = {(g["T"], g["k"]): g for g in res["grid"]}
        assert by[(5.0, 1)]["monotone"] and not by[(1.0, 1)]["monotone"]
        assert len(res["grid"]) == 3

    def test_uses_only_forward_windows_ending_before_the_cutoff(self):
        spy, pit = self._setup()
        res = prr.select_calibration_cell(pit, spy, [(5.0, 1)])
        pre = spy.index[spy.index < pd.Timestamp("2025-01-01")]
        assert res["n_usable_dates"] == len(pre) - prr.CALIBRATION_HORIZON_SESSIONS
        # Scrambling every reading on or after the cutoff changes nothing.
        pit2 = pit.copy()
        late = pit2.index >= pd.Timestamp("2024-12-01")
        pit2.loc[late, cal_column(5.0, 1, "risk_score")] = 0.0
        late_end = pit2.index > pre[len(pre) - prr.CALIBRATION_HORIZON_SESSIONS - 1]
        pit3 = pit.copy()
        pit3.loc[late_end, cal_column(5.0, 1, "risk_score")] = 0.99
        assert prr.select_calibration_cell(pit3, spy, [(5.0, 1)]) == res

    def test_two_saturated_buckets_are_not_enough(self):
        # Saturated readings populate only the end buckets: a two-point
        # comparison is not a calibration (>= 3 buckets of >= 30 required).
        spy, pit = self._setup()
        good = pit[cal_column(5.0, 1, "risk_score")]
        pit[cal_column(5.0, 1, "risk_score")] = (good > 0.5).astype(float)
        res = prr.select_calibration_cell(pit, spy, [(5.0, 1)])
        g = res["grid"][0]
        assert g["populated_buckets"] == 2 and not g["monotone"]
        assert g["reason"] == "fewer_than_3_populated_buckets"
        assert res["selected"] is None

    def test_thin_buckets_do_not_count(self):
        spy, pit = self._setup()
        res = prr.select_calibration_cell(pit, spy, [(5.0, 1)], min_bucket_obs=10_000)
        assert res["selected"] is None and res["grid"][0]["populated_buckets"] == 0

    def test_tau_floor(self):
        spy, pit = self._setup()
        res = prr.select_calibration_cell(pit, spy, [(5.0, 1)], min_tau=1.01)
        assert res["selected"] is None
        assert res["grid"][0]["reason"].startswith("kendall_tau_below")

    def test_no_monotone_cell_fails_closed(self):
        spy, pit = self._setup()
        res = prr.select_calibration_cell(pit, spy, [(1.0, 1)])
        assert res["selected"] is None and res["reason"] == "no_monotone_cell"

    def test_forward_max_drawdown(self):
        s = pd.Series([100, 90, 95, 80, 120], index=pd.bdate_range("2024-01-01", periods=5), dtype=float)
        f = prr.forward_max_drawdown(s, horizon=2)
        assert f.iloc[0] == pytest.approx(0.10)
        assert f.iloc[1] == pytest.approx(1 - 80 / 95)
        assert f.iloc[3:].isna().all()


class TestDiagnostics:
    def test_windows_state_coverage_honestly(self):
        n = 30
        m = _market({"A": [60] + [50] * (n - 1)}, n)
        sim = _sim(m)
        w = prr.window_results(sim)
        assert w["2022"]["coverage"] == "not covered"
        assert w["2025"]["coverage"] == "not covered"
        diag = prr.trading_diagnostics(sim)
        assert diag["entries_total"] == 1 and diag["top_day_entry_share"] == 1.0
        assert diag["entries_per_day_max"] == 1

    def test_failed_calibration_falls_back_to_the_shipped_default(self):
        res = prr.resolve_calibration_cell({"selected": None, "reason": "no_monotone_cell"}, (1.0, 1))
        assert res["cell"] == (1.0, 1)
        t = res["calibration_test"]
        assert t["passed"] is False and t["cell_used"] == "shipped_default"
        assert t["reason"] == "no_monotone_cell" and "NOT shown to be monotone" in t["statement"]
        ok = prr.resolve_calibration_cell({"selected": {"T": 5.0, "k": 1}, "reason": None}, (1.0, 1))
        assert ok["cell"] == (5.0, 1)
        assert ok["calibration_test"] == {"passed": True, "reason": None, "cell_used": "grid_selected",
                                          "cell": {"T": 5.0, "k": 1}}

    def test_shipped_default_is_the_settings_field_default(self):
        from settings import Settings

        f = Settings.model_fields
        assert (f["HMM_CALIBRATION_TEMPERATURE"].default, f["HMM_CALIBRATION_SMOOTHING_SESSIONS"].default,
                f["HMM_SIDEWAYS_RISK_WEIGHT"].default,
                f["HMM_CALIBRATION_TRANSITION_FLOOR"].default) == (20.0, 1, 0.5, 0.03)

    def test_family_selection_uses_fifteen_trials(self):
        idx = pd.bdate_range("2020-01-01", periods=600)
        rets = {k: pd.Series(np.random.RandomState(i).normal(0.0003 * (i + 1), 0.01, len(idx)), index=idx)
                for i, k in enumerate(prr.VARIANTS)}
        out = prr.family_selection_and_dsr(rets)
        assert out["effective_trials"] == prr.EFFECTIVE_TRIALS == 15
        assert out["trial_breakdown"] == {"variants": 10, "unused_calibration_cells": 5}
        best = max(rets, key=lambda k: rets[k].mean() / rets[k].std())
        assert out["harness_selected_variant"] == best
        seven = prr.family_selection_and_dsr(rets, n_trials=7)
        for k in rets:
            assert out["per_variant"][k]["dsr_family_trials"] <= seven["per_variant"][k]["dsr_family_trials"]

    def test_headline_metrics_split_at_2025(self):
        idx = pd.bdate_range("2024-12-20", periods=20)
        r = pd.Series(0.001, index=idx)
        full = prr.headline_metrics(r)
        oos = prr.headline_metrics(r, start="2025-01-01")
        assert full["n_days"] == 20 and oos["n_days"] < 20 and oos["span"][0] >= "2025-01-01"
        assert prr.headline_metrics(r, start="2030-01-01")["sharpe"] is None

    def test_regime_diagnostics_relabel_and_ambiguous_rate(self):
        idx = pd.bdate_range("2024-01-01", periods=6)
        pit = pd.DataFrame(index=idx)
        pit["status"] = "ok"
        pit["refit"] = [True, False, True, False, True, False]
        pit["raw_label"] = ["bull", "bull", "bear", "bear", "bear", "bull"]
        pit["raw_label_pre_refit"] = [None, None, "bull", None, "bear", None]
        pit["raw_risk_on"] = 0.5
        reg = prr.RegimeInputs(multiplier=pd.Series(0.5, index=idx), block=pd.Series(False, index=idx),
                               kill=pd.Series(False, index=idx), label=pit["raw_label"])
        d = prr.regime_diagnostics(reg, pit, prr.VARIANTS["V0"], None)
        assert d["refits"] == 3
        assert d["relabel_rate"] == pytest.approx(0.5)  # 1 of the 2 comparable refits


def _daily(values, start="2024-01-01"):
    """A business-day NET return series (NaN stays NaN)."""
    return pd.Series(values, index=pd.bdate_range(start, periods=len(values)), dtype=float)


class TestActiveSpanMetrics:
    """``active_span_metrics``: the replay's span from its first NON-ZERO net return
    to the last date. A disclosure, not a gate: unmeasurable fields are None
    (CONSTRAINT #4), never 0.0."""

    KEYS = {"first_active_date", "active_days", "total_days", "active_share",
            "sharpe", "max_drawdown", "total_return"}

    def test_all_zero_series_is_unmeasurable_except_total_days(self):
        out = prr.active_span_metrics(_daily([0.0] * 30))
        assert set(out) == self.KEYS
        assert out["total_days"] == 30
        # `is None`, not falsiness: a 0.0 would read as a measured, flat result.
        assert all(v is None for k, v in out.items() if k != "total_days"), out

    def test_empty_series(self):
        for empty in (_daily([]), pd.Series(dtype=float)):
            out = prr.active_span_metrics(empty)
            assert set(out) == self.KEYS and out["total_days"] == 0
            assert all(v is None for k, v in out.items() if k != "total_days"), out

    def test_all_nan_series_is_unmeasurable_but_counts_its_days(self):
        out = prr.active_span_metrics(_daily([np.nan] * 12))
        assert out["total_days"] == 12
        assert all(v is None for k, v in out.items() if k != "total_days"), out

    def test_flat_then_active_matches_the_modules_own_metrics_on_the_tail(self):
        flat, n_active = 40, 60
        tail_vals = np.random.RandomState(3).normal(0.002, 0.01, n_active)
        r = _daily([0.0] * flat + list(tail_vals))
        tail = r.iloc[flat:]

        out = prr.active_span_metrics(r)

        assert out["first_active_date"] == str(r.index[flat].date())
        assert out["active_days"] == n_active and out["total_days"] == 100
        assert out["active_share"] == pytest.approx(0.6, abs=1e-12)
        assert out["sharpe"] == pytest.approx(sharpe_ratio(tail, freq=252), abs=1e-12)
        assert out["max_drawdown"] == pytest.approx(prr._max_drawdown(tail), abs=1e-12)
        assert out["total_return"] == pytest.approx(float(np.expm1(np.log1p(tail).sum())), abs=1e-12)
        # The leading flat days really are cut off, not averaged in.
        assert abs(out["sharpe"] - sharpe_ratio(r, freq=252)) > 1e-3

    def test_hand_computed_span_drawdown_and_return(self):
        # Span starts at +10%: equity 1.10 -> 0.88 -> 0.924, so the peak-to-trough
        # drawdown is 1 - 0.88/1.10 and the compounded return is 0.924 - 1.
        out = prr.active_span_metrics(_daily([0.0, 0.0, 0.10, -0.20, 0.05]))
        assert out["first_active_date"] == "2024-01-03"
        assert (out["active_days"], out["total_days"]) == (3, 5)
        assert out["active_share"] == pytest.approx(0.6, abs=1e-12)
        assert out["max_drawdown"] == pytest.approx(0.2, abs=1e-12)
        assert out["total_return"] == pytest.approx(-0.076, abs=1e-12)

    def test_zero_days_inside_the_span_count(self):
        r = _daily([0.0, 0.01, 0.0, 0.0, -0.01, 0.02])
        out = prr.active_span_metrics(r)
        assert out["first_active_date"] == str(r.index[1].date())
        assert out["active_days"] == 5 and out["total_days"] == 6
        assert out["sharpe"] == pytest.approx(sharpe_ratio(r.iloc[1:], freq=252), abs=1e-12)

    def test_a_negative_first_return_starts_the_span(self):
        r = _daily([0.0, 0.0, -0.03, 0.01, 0.0])
        out = prr.active_span_metrics(r)
        assert out["first_active_date"] == str(r.index[2].date()) and out["active_days"] == 3
        assert out["total_return"] == pytest.approx(0.97 * 1.01 - 1.0, abs=1e-12)
        assert out["max_drawdown"] == pytest.approx(prr._max_drawdown(r.iloc[2:]), abs=1e-12)

    # `_max_drawdown` anchors the peak at the starting equity 1.0, so a loss on the first
    # bar is a drawdown (the span cut removes the flat day that used to hide a bad anchor).
    @pytest.mark.parametrize("vals,dd", [([-0.02], 0.02), ([-0.02, 0.05], 0.02), ([0.0, -0.02], 0.02),
                                         ([0.05, -0.02], 0.02), ([0.01, 0.02], 0.0)])
    def test_max_drawdown_is_measured_from_the_starting_equity(self, vals, dd):
        assert prr._max_drawdown(_daily(vals)) == pytest.approx(dd, abs=1e-12)

    @pytest.mark.parametrize("vals,dd", [([0.0, 0.0, -0.03, 0.01, 0.0], 0.03), ([0.0] * 5 + [-0.02], 0.02)])
    def test_a_first_bar_loss_counts_as_drawdown_from_starting_equity(self, vals, dd):
        out = prr.active_span_metrics(_daily(vals))
        assert out["max_drawdown"] == pytest.approx(dd, abs=1e-12)

    @pytest.mark.parametrize("last", [0.02, -0.02])
    def test_single_active_day_at_the_end_has_no_sharpe(self, last):
        r = _daily([0.0] * 29 + [last])
        out = prr.active_span_metrics(r)
        assert out["first_active_date"] == str(r.index[-1].date())
        assert out["active_days"] == 1 and out["total_days"] == 30
        assert out["active_share"] == pytest.approx(1 / 30, abs=1e-12)
        assert out["sharpe"] is None  # one observation has no std: unmeasurable, not 0.0
        assert out["max_drawdown"] == pytest.approx(prr._max_drawdown(r.iloc[-1:]), abs=1e-12)
        assert out["total_return"] == pytest.approx(last, abs=1e-12)

    def test_constant_return_span_has_degenerate_std_so_sharpe_is_none(self):
        out = prr.active_span_metrics(_daily([0.001] * 20))
        assert out["active_days"] == 20 and out["active_share"] == 1.0
        assert out["sharpe"] is None  # never the ~1e16 noise ratio or inf
        assert out["total_return"] == pytest.approx(1.001 ** 20 - 1.0, abs=1e-12)

    def test_nan_returns_are_flat_for_first_active_detection(self):
        # NaN != 0.0 is True, so a naive `r != 0` would start the span on day 0.
        r = _daily([np.nan, np.nan, 0.0, np.nan, 0.01, 0.0, np.nan, 0.02])
        out = prr.active_span_metrics(r)
        assert out["first_active_date"] == str(r.index[4].date())
        assert out["active_days"] == 4 and out["total_days"] == 8  # NaN days stay counted
        assert out["max_drawdown"] == pytest.approx(prr._max_drawdown(r.iloc[4:]), abs=1e-12)
        assert out["total_return"] == pytest.approx(1.01 * 1.0 * 1.0 * 1.02 - 1.0, abs=1e-12)
        assert out["sharpe"] == pytest.approx(sharpe_ratio(r.iloc[4:], freq=252), abs=1e-12)

    def test_result_is_json_native_with_no_nan_leaking(self):
        r = _daily([0.0] * 5 + list(np.random.RandomState(5).normal(0.001, 0.01, 30)))
        out = prr.active_span_metrics(r)
        json.dumps(out, allow_nan=False)  # raises on NaN/inf: it is written into the diagnostics file
        assert type(out["active_days"]) is int and type(out["total_days"]) is int
        assert type(out["sharpe"]) is float and isinstance(out["first_active_date"], str)

    def test_does_not_mutate_its_input(self):
        r = _daily([np.nan, 0.0, 0.01, -0.02, 0.0])
        before = r.copy()
        prr.active_span_metrics(r)
        pd.testing.assert_series_equal(r, before)

    # -- lookahead: the span's START is the one point-in-time quantity --------------

    @staticmethod
    def _first_active(series, _t):
        # verify_no_lookahead perturbs with 99999.9 "returns", which overflows the
        # equity curve inside the drawdown/return fields; only the date is compared.
        with np.errstate(all="ignore"):
            return prr.active_span_metrics(series)["first_active_date"]

    @staticmethod
    def _series_first_active_at(pos, n=100, seed=11):
        vals = np.random.RandomState(seed).normal(0.001, 0.01, n)
        vals[:pos] = 0.0
        return _daily(vals)

    def test_perturbing_bars_after_t_cannot_move_a_start_at_or_before_t(self):
        r = self._series_first_active_at(25)
        assert verify_no_lookahead(self._first_active, r, t=60)
        assert verify_no_lookahead(self._first_active, r, t=25)  # boundary: the start bar itself

    def test_the_perturbation_has_power_when_t_precedes_the_start(self):
        # Sanity for the test above: the same helper must DETECT a change when the
        # perturbed region contains the first non-zero bar.
        r = self._series_first_active_at(25)
        assert not verify_no_lookahead(self._first_active, r, t=10)

    @pytest.mark.parametrize("mutation", ["zeros", "nan", "negative", "large"])
    def test_any_future_mutation_leaves_the_start_and_prefix_unchanged(self, mutation):
        r = self._series_first_active_at(25)
        t = 60
        mutated = r.copy()
        mutated.iloc[t + 1:] = {"zeros": 0.0, "nan": np.nan, "negative": -0.5, "large": 5.0}[mutation]
        assert not mutated.equals(r)  # the future really was changed
        a, b = prr.active_span_metrics(r), prr.active_span_metrics(mutated)
        assert a["first_active_date"] == b["first_active_date"] == str(r.index[25].date())
        assert a["total_days"] == b["total_days"]
        # The span's start is the same when the series is cut at t: the past alone decides it.
        assert prr.active_span_metrics(r.iloc[:t + 1])["first_active_date"] == a["first_active_date"]
        assert prr.active_span_metrics(mutated.iloc[:t + 1]) == prr.active_span_metrics(r.iloc[:t + 1])


# ---------------------------------------------------------------------------
# scripts/refresh_validations.py wiring
# ---------------------------------------------------------------------------

class TestRegistry:
    def test_ten_variants_and_the_family_are_registered_on_the_blend_universe(self):
        import scripts.refresh_validations as rv

        ids = [s.strategy_id for s in prr.VARIANTS.values()] + [prr.FAMILY_STRATEGY_ID]
        assert ids == [
            "paper_rules_v0_hmm_raw", "paper_rules_v0x_hmm_raw_runup", "paper_rules_v1_hmm_calibrated",
            "paper_rules_v2_caps", "paper_rules_v3_caps_stop", "paper_rules_v3x_caps_stop_runup",
            "paper_rules_v3r_raw_caps_stop",
            "paper_rules_v3rx_raw_caps_stop_runup", "paper_rules_naive_sma200_vix",
            "paper_rules_no_regime", "paper_rules_family",
        ]
        blend_universe = rv.STRATEGY_REGISTRY["signal_replay_balanced_blend"][2]
        for sid in ids:
            fn, turnover, universe = rv.STRATEGY_REGISTRY[sid]
            assert callable(fn)
            assert universe == blend_universe
            assert 0 < turnover <= 0.10

    def _bundle(self):
        idx = pd.bdate_range("2024-01-01", periods=40)
        sims = {}
        for i, key in enumerate(prr.VARIANTS):
            r = pd.Series(np.random.RandomState(i).normal(0, 0.01, len(idx)), index=idx)
            daily = pd.DataFrame({"exposure": 0.5, "return": r}, index=idx)
            sims[key] = prr.SimResult(returns=r, daily=daily, trades=[], counters={})
        return {
            "dates": idx, "sims": sims, "errors": {}, "y": pd.Series(0.0, index=idx),
            "family_diagnostics": {"calibration": {"selected": {"T": 5.0, "k": 1}},
                                   "variants": {k: {"strategy_id": prr.VARIANTS[k].strategy_id}
                                                for k in prr.VARIANTS}},
        }

    def test_v3r_is_the_raw_hmm_with_pr_bs_caps_and_stop(self):
        v3r, v3, v0 = prr.VARIANTS["V3R"], prr.VARIANTS["V3"], prr.VARIANTS["V0"]
        assert v3r.regime == v0.regime == "raw"
        assert (v3r.entry_cap, v3r.sector_cap, v3r.atr_stop_multiple, v3r.cooldown_days) == \
            (v3.entry_cap, v3.sector_cap, v3.atr_stop_multiple, v3.cooldown_days) == (3, 2, 2.5, 5)
        assert len(prr.VARIANTS) == prr.N_VARIANTS == 10
        assert prr.EFFECTIVE_TRIALS == 15

    def test_family_adapter_returns_ten_trials_with_zero_turnover(self):
        import scripts.refresh_validations as rv

        bundle = self._bundle()
        with patch.object(rv, "_paper_rules_family", return_value=bundle):
            X, y, fn = rv.STRATEGY_REGISTRY["paper_rules_family"][0](pd.DataFrame(), {})
        assert callable(fn)
        trials = fn(X, y, X, y)
        assert len(trials) == 10
        assert {t["params"] for t in trials} == {s.strategy_id for s in prr.VARIANTS.values()}
        assert all(t["turnover"] == 0.0 for t in trials)
        assert set(fn.diagnostics["variants"]) == set(prr.VARIANTS)

    def test_variant_adapter_returns_one_trial(self):
        import scripts.refresh_validations as rv

        bundle = self._bundle()
        with patch.object(rv, "_paper_rules_family", return_value=bundle):
            X, y, fn = rv.STRATEGY_REGISTRY["paper_rules_v1_hmm_calibrated"][0](pd.DataFrame(), {})
        trials = fn(X, y, X, y)
        assert [t["params"] for t in trials] == ["paper_rules_v1_hmm_calibrated"]
        pd.testing.assert_series_equal(trials[0]["test_returns"], bundle["sims"]["V1"].returns)
        assert list(fn.diagnostics["variants"]) == ["V1"]

    def test_family_builder_measures_the_runup_on_the_full_close_history(self):
        """_compute_paper_rules_family hands every variant a market whose
        run-up is the live ROC_20 on the FULL closes (so the first decision
        dates after the score panel's warm-up trim are measured), aligned to
        the decision dates."""
        import types

        import scripts.refresh_validations as rv
        import validation.pit_hmm_regime as pit_mod

        full = pd.bdate_range("2023-01-02", periods=60)
        rng = np.random.RandomState(5)
        closes = pd.DataFrame({t: 100.0 * np.exp(np.cumsum(rng.normal(0, 0.02, len(full))))
                               for t in ("SPY", "AAA", "BBB")}, index=full)
        dates = full[30:]  # the panel's post-warm-up index
        tickers = ["AAA", "BBB"]
        panel = types.SimpleNamespace(
            raw_scores=pd.DataFrame(60.0, index=dates, columns=tickers),
            tickers=tickers,
            ohlcv={t: pd.DataFrame({"Open": closes[t], "High": closes[t], "Low": closes[t],
                                    "Close": closes[t]}) for t in tickers},
            vol_proxy={t: pd.Series(0.3, index=full) for t in tickers},
            sectors={t: "Tech" for t in tickers},
            macro_dtos={}, common_index=full,
            returns={t: closes[t].pct_change() for t in tickers},
        )
        seen = []

        def _capture(market, regime, spec, **kw):
            seen.append(market)
            raise RuntimeError("captured")

        empty_pit = pd.DataFrame({"status": pd.Series(dtype=object)})
        with patch.object(rv, "_signal_replay_panel", return_value=panel), \
                patch.object(pit_mod, "load_macro_from_store", return_value={}), \
                patch.object(pit_mod, "build_pit_hmm_series", return_value=empty_pit), \
                patch.object(prr, "select_calibration_cell",
                             return_value={"selected": None, "reason": "no_monotone_cell"}), \
                patch.object(prr, "regime_inputs", return_value=_regime(dates)), \
                patch.object(prr, "simulate_paper_rules", side_effect=_capture):
            out = rv._compute_paper_rules_family(closes, cache=False)
        assert set(out["errors"]) == set(prr.VARIANTS)  # each variant dead-lettered, none skipped
        market = seen[0]
        expect = prr.compute_runup_20d(closes[tickers]).reindex(dates)
        pd.testing.assert_frame_equal(market.runup_20d, expect, check_exact=True)
        assert market.runup_20d.iloc[0].notna().all()  # measured from the first decision date
        # Derived from the warm-up-trimmed close instead, the first 21 rows would be NaN.
        assert prr.compute_runup_20d(market.close).iloc[0].isna().all()

    def test_unbuilt_variant_raises_and_the_family_is_never_partial(self):
        import scripts.refresh_validations as rv

        bundle = self._bundle()
        del bundle["sims"]["V1"]
        bundle["errors"]["V1"] = "paper_rules_v1_hmm_calibrated: no monotone cell"
        with patch.object(rv, "_paper_rules_family", return_value=bundle):
            with pytest.raises(RuntimeError, match="no monotone cell"):
                rv.STRATEGY_REGISTRY["paper_rules_v1_hmm_calibrated"][0](pd.DataFrame(), {})
            with pytest.raises(RuntimeError, match="no monotone cell"):
                rv.STRATEGY_REGISTRY["paper_rules_family"][0](pd.DataFrame(), {})
            X, y, fn = rv.STRATEGY_REGISTRY["paper_rules_no_regime"][0](pd.DataFrame(), {})
            assert len(fn(X, y, X, y)) == 1


# ---------------------------------------------------------------------------
# signal_replay_balanced_blend byte-identity + the panel memo
# ---------------------------------------------------------------------------

_REFERENCE = Path(__file__).resolve().parent / "fixtures" / "signal_replay_adapter_reference_pre_pr_c.py"


def _reference_adapter():
    import scripts.refresh_validations as rv

    ns: dict = {}
    exec(compile(_REFERENCE.read_text(encoding="utf-8"), str(_REFERENCE), "exec"), rv.__dict__, ns)
    return ns["_reference_build_signal_replay_adapter"]


def _blend_inputs():
    from tests.test_validation_signal_replay import _synthetic_closes

    closes = _synthetic_closes(["SPY", "AAA", "BBB", "CCC"], n_days=560)
    ohlcv = {}
    for t in ("AAA", "BBB"):
        c = closes[t]
        ohlcv[t] = pd.DataFrame({"Open": c * 0.999, "High": c * 1.01, "Low": c * 0.99,
                                 "Close": c, "Volume": 1e6})
    return closes, ohlcv


def _run(fn, closes, ohlcv):
    from tests.test_validation_signal_replay import _mock_store

    store = _mock_store(closes.index)
    sectors = {"AAA": "Technology", "BBB": "Energy", "CCC": "Technology"}
    with patch("data.historical_store.HistoricalStore", return_value=store), \
            patch("scripts.refresh_validations._load_ticker_sectors", return_value=sectors), \
            patch("scripts.refresh_validations._download_ohlcv", return_value=ohlcv):
        return fn(closes)


class TestBalancedBlendByteIdentity:
    def test_refactored_adapter_matches_the_pre_pr_c_adapter_exactly(self):
        import scripts.refresh_validations as rv

        closes, ohlcv = _blend_inputs()
        X0, y0, p0 = _run(_reference_adapter(), closes, ohlcv)
        X1, y1, p1 = _run(rv._build_signal_replay_adapter, closes, ohlcv)
        assert len(X0) > 20
        pd.testing.assert_frame_equal(X1, X0, check_exact=True)
        pd.testing.assert_series_equal(y1, y0, check_exact=True)
        assert list(p1) == list(p0) == ["SignalReplay_TopHalf"]
        assert np.array_equal(p1["SignalReplay_TopHalf"].to_numpy(), p0["SignalReplay_TopHalf"].to_numpy())
        pd.testing.assert_index_equal(p1["SignalReplay_TopHalf"].index, p0["SignalReplay_TopHalf"].index)

    def test_short_window_still_returns_empty(self):
        import scripts.refresh_validations as rv

        closes, ohlcv = _blend_inputs()
        X, y, pre = _run(rv._build_signal_replay_adapter, closes.iloc[:500], ohlcv)
        assert X.empty and y.empty and pre == {}

    def test_panel_is_memoized_only_inside_the_run_scope(self):
        import scripts.refresh_validations as rv

        closes, _ = _blend_inputs()
        calls = []

        def fake(c):
            calls.append(1)
            return None

        with patch.object(rv, "_compute_signal_replay_panel", side_effect=fake):
            rv._signal_replay_panel(closes)
            rv._signal_replay_panel(closes)
            assert len(calls) == 2  # no scope: fresh each call
            with rv.signal_replay_panel_memo():
                rv._signal_replay_panel(closes)
                rv._signal_replay_panel(closes.copy())
                with rv.signal_replay_panel_memo():  # re-entrant
                    rv._signal_replay_panel(closes)
                assert len(calls) == 3
                rv._signal_replay_panel(closes * 1.01)
                assert len(calls) == 4
            rv._signal_replay_panel(closes)
            assert len(calls) == 5
        assert rv._SIGNAL_REPLAY_PANEL_MEMO is None


class TestGuardBlockedStopDisclosure:
    """Follow-up to #1439 (backlog F3): the replay records the stops the 50% bad-price guard
    blocked when the multiple would have fired, without changing the simulation."""

    def _stop_market(self, closes_after):
        n = 3 + len(closes_after)
        closes = [100, 100, 100] + closes_after
        return _market({"A": [60, 50] + [50] * (n - 2)}, n, closes={"A": closes},
                       opens={"A": closes}, atr=4.0)

    def test_a_gap_below_half_is_counted_and_held(self):
        m = self._stop_market([49.0, 40.0, 45.0])  # ratio 0.49, 0.40, 0.45; stop level 90
        sim = _sim(m, spec=prr.VARIANTS["V3"])
        assert sim.counters["exits_stop_atr"] == 0  # unchanged: the guard still holds it
        assert sim.counters["stop_guard_blocked_positions"] == 1
        assert sim.counters["stop_guard_blocked_days"] == sim.counters["stop_skipped_price_ratio"] > 0
        rows = sim.trades + sim.open_at_end
        assert len(rows) == 1
        assert rows[0]["guard_blocked_days"] == sim.counters["stop_guard_blocked_days"]
        assert rows[0]["guard_min_price_ratio"] == pytest.approx(0.40)

    def test_ordinary_stop_and_no_atr_are_not_counted(self):
        sim = _sim(self._stop_market([95, 90.0, 90, 90]), spec=prr.VARIANTS["V3"])
        assert sim.counters["stop_guard_blocked_days"] == 0
        assert sim.counters["stop_guard_blocked_positions"] == 0
        assert sim.trades[0]["guard_blocked_days"] == 0 and sim.trades[0]["guard_min_price_ratio"] is None
        m = self._stop_market([40.0, 40.0, 40.0])
        m.atr = m.atr * np.nan
        sim = _sim(m, spec=prr.VARIANTS["V3"])
        assert sim.counters["stop_skipped_price_ratio"] > 0 and sim.counters["stop_guard_blocked_days"] == 0

    def test_the_upper_band_is_not_a_blocked_stop(self):
        sim = _sim(self._stop_market([250.0, 250.0]), spec=prr.VARIANTS["V3"])
        assert sim.counters["stop_skipped_price_ratio"] > 0 and sim.counters["stop_guard_blocked_days"] == 0

    def test_the_position_still_exits_the_same_way(self):
        # Blocked while below half, then the price recovers to 95 and falls to 90 (ratio 0.9,
        # stop level 90): the ordinary stop fires as before and the trade carries the disclosure.
        m = self._stop_market([49.0, 40.0, 45.0, 95.0, 90.0, 90.0])
        sim = _sim(m, spec=prr.VARIANTS["V3"])
        assert sim.counters["exits_stop_atr"] == 1 and sim.trades[0]["reason"] == "stop_atr"
        assert sim.trades[0]["exit_date"] == m.scores.index[8]
        assert sim.trades[0]["guard_blocked_days"] == 3
        assert sim.counters["stop_skipped_price_ratio"] == 3
