"""
tests/test_paper_rules_tail_attribution.py

The read-only left-tail attribution for the paper-rules replay (backlog F4,
validation/paper_rules_tail_attribution.py), on hand-built panels and the seeded
synthetic bundle, each with a planted catastrophic trade:

* the planted trade is the worst trade and gets the right primary cause: the stop's
  price-ratio guard (a slide below 0.5 x entry), a gap through the stop, a suspect bar
  (reverting jump) vs a real crash (persisting jump);
* daily P&L reconstruction reconciles with the simulator's equity;
* the zero-inflation kurtosis decomposition, PSR(0) against the library DSR;
* the rule toggles never leak: the stop-guard patch restores the replay constants
  (even on error) and never touches execution.paper_entry_rules;
* SimResult.open_at_end and the family bundle's market / regimes / sim_kwargs keys;
* the CLI (--help, synthetic run writes JSON + Markdown, fmp failure exits 2).
"""
from __future__ import annotations

import json
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from validation import paper_rules_replay as prr
from validation import paper_rules_tail_attribution as ta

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


def _market(scores, closes, opens=None, atr=4.0, vol=0.5):
    n = len(next(iter(closes.values())))
    idx = pd.bdate_range("2024-01-01", periods=n)
    tick = list(scores)
    cl = pd.DataFrame({t: closes[t] for t in tick}, index=idx, dtype=float)
    op = pd.DataFrame({t: (opens or {}).get(t, list(cl[t])) for t in tick}, index=idx, dtype=float)
    return prr.ReplayMarket(
        scores=pd.DataFrame({t: scores[t] for t in tick}, index=idx, dtype=float),
        open=op, close=cl,
        vol=pd.DataFrame(vol, index=idx, columns=tick),
        atr=pd.DataFrame(atr, index=idx, columns=tick),
        sectors={t: "Tech" for t in tick},
    )


def _regime(idx, mult=1.0):
    return prr.RegimeInputs(multiplier=pd.Series(mult, index=idx, dtype=float),
                            block=pd.Series(False, index=idx), kill=pd.Series(False, index=idx))


def _run(market, key="V3", cost_model=None):
    spec = prr.VARIANTS[key]
    regime = _regime(market.scores.index)
    sim = prr.simulate_paper_rules(market, regime, spec, cost_model=cost_model or _ZeroCost(), **SIZING)
    return sim, regime, spec


def _prev_close_opens(closes):
    """Opens equal to the previous close: every move happens intraday (no overnight gap)."""
    return [closes[0]] + list(closes[:-1])


# ---------------------------------------------------------------------------
# Planted catastrophic trades
# ---------------------------------------------------------------------------

class TestPlantedCatastrophe:
    def _guard_slide(self):
        # Entry 100 (decision row 0, fill at the open of row 1). ATR 25 -> stop 37.5, so any
        # close at or below the stop has close / entry < 0.5 and the guard skips the stop.
        # No overnight gap (open = previous close), no single move of 40% or more.
        # Slide to 35, then on down to 7.
        closes = [100, 100, 100, 80, 60, 45, 35, 25, 16, 10, 7, 7]
        scores = [60] + [50] * 9 + [30, 50]          # HOLD until a RISK REDUCE on row 10
        return _market({"A": scores, "B": [50] * 12},
                       {"A": closes, "B": [50.0] * 12},
                       opens={"A": _prev_close_opens(closes), "B": [50.0] * 12}, atr=25.0)

    def test_slide_below_half_entry_is_attributed_to_the_stop_guard(self):
        m = self._guard_slide()
        sim, regime, spec = _run(m)
        assert sim.counters["stop_skipped_price_ratio"] > 0  # premise: the guard fired
        led = ta.trade_ledger(sim, m, regime, spec)
        row = led.iloc[0]
        assert row["guard_blocked_stop_days"] >= 1
        assert not row["gap_through_stop"]
        assert row["loss_after_guard_block"] >= ta.GUARD_LOSS_SHARE * -row["pnl"]
        out = ta.attribute_worst_trades(led, spec, tail_quantile=0.5)
        worst = out["worst"][0]
        assert worst["symbol"] == "A"
        assert worst["primary_cause"] == "stop_guard_skip"
        assert worst["bucket"] == "exit_rule"

    def test_turning_the_guard_off_cuts_the_planted_loss_and_restores_constants(self):
        m = self._guard_slide()
        regime = _regime(m.scores.index)
        lo, hi = prr.STOP_MIN_PRICE_RATIO, prr.STOP_MAX_PRICE_RATIO
        from execution import paper_entry_rules as per
        live_lo = per.STOP_MIN_PRICE_RATIO
        kw = dict(SIZING, cost_model=_ZeroCost())
        base = ta._run_toggle("base", m, {"V3": regime}, prr.VARIANTS["V3"], "V3", kw)
        off = ta._run_toggle("stop_guard_off", m, {"V3": regime}, prr.VARIANTS["V3"], "V3", kw)
        assert off.trades[0]["pnl"] > base.trades[0]["pnl"]           # stopped out at 35, not 5
        assert off.trades[0]["reason"] == "stop_atr"
        assert (prr.STOP_MIN_PRICE_RATIO, prr.STOP_MAX_PRICE_RATIO) == (lo, hi)
        assert per.STOP_MIN_PRICE_RATIO == live_lo

    def test_guard_patch_restores_even_on_error(self):
        lo, hi = prr.STOP_MIN_PRICE_RATIO, prr.STOP_MAX_PRICE_RATIO
        with pytest.raises(RuntimeError):
            with ta.stop_guard_disabled():
                assert prr.STOP_MIN_PRICE_RATIO == 0.0
                raise RuntimeError("boom")
        assert (prr.STOP_MIN_PRICE_RATIO, prr.STOP_MAX_PRICE_RATIO) == (lo, hi)

    def test_gap_through_the_stop_is_gap_risk(self):
        # ATR 4 -> stop 90. Close 95, then the open gaps to 70 (inside the guard: 0.7).
        closes = [100, 100, 100, 95, 70, 70, 70, 70]
        opens = [100, 100, 100, 95, 70, 70, 70, 70]
        m = _market({"A": [60] + [50] * 7}, {"A": closes}, opens={"A": opens}, atr=4.0)
        sim, regime, spec = _run(m)
        assert sim.trades[0]["reason"] == "stop_atr"
        led = ta.trade_ledger(sim, m, regime, spec)
        assert bool(led.iloc[0]["gap_through_stop"])
        assert led.iloc[0]["excess_loss"] > 0
        worst = ta.attribute_worst_trades(led, spec)["worst"][0]
        assert worst["primary_cause"] == "gap_through_stop"
        assert worst["bucket"] == "gap_risk"

    def test_reverting_jump_is_data_quality_and_a_persisting_crash_is_not(self):
        bad = [100, 100, 100, 100, 50, 100, 100, 100]      # one bad bar that reverts
        crash = [100, 100, 100, 100, 55, 55, 54, 54]         # a real move that persists
        assert ta.suspect_bar_days(np.array(bad, float), 1, 7) == (1, 0)  # counted once
        assert ta.suspect_bar_days(np.array(crash, float), 1, 7) == (0, 0)
        split = [100, 100, 100, 50.2, 50, 50, 50, 50]         # 2:1 split mis-adjustment?
        assert ta.suspect_bar_days(np.array(split, float), 1, 7) == (0, 1)
        m = _market({"A": [60] + [50] * 6 + [30]}, {"A": bad}, opens={"A": _prev_close_opens(bad)}, atr=1.0)
        sim, regime, spec = _run(m, key="V2")  # no stop: the bar alone
        led = ta.trade_ledger(sim, m, regime, spec)
        tags = ta.trade_tags(led.iloc[0], spec, oversized_weight=float("inf"))
        assert tags[0] == "data_quality"

    def test_a_split_ratio_move_never_outranks_a_real_cause(self):
        # A persisting exact halving with no stop rule: no_stop_rule stays primary and the
        # split-ratio tag is informational only.
        closes = [100, 100, 100, 100, 50, 50, 50, 50]
        m = _market({"A": [60] + [50] * 6 + [30]}, {"A": closes},
                    opens={"A": _prev_close_opens(closes)}, atr=1.0)
        sim, regime, spec = _run(m, key="V2")
        led = ta.trade_ledger(sim, m, regime, spec)
        tags = ta.trade_tags(led.iloc[0], spec, oversized_weight=float("inf"))
        assert tags[0] == "no_stop_rule" and "possible_split_ratio_move" in tags

    def test_synthetic_bundle_puts_the_planted_trade_in_the_tail(self):
        b = ta.synthetic_bundle(seed=7)
        res = ta.run_attribution(b, data_source="synthetic test")
        worst = res["base"]["worst_trades"]["worst"]
        assert worst and worst[0]["symbol"] == "CRSH"
        assert "stop_guard_skip" in worst[0]["tags"] and "gap_through_stop" in worst[0]["tags"]
        assert worst[0]["bucket"] == "gap_risk"  # most of the loss came at the gap
        ref = res["reference"]
        assert ref["variant"] == "NONE"
        assert ref["worst_trades"]["worst"][0]["symbol"] == "CRSH"
        assert res["label"] == ta.DIAGNOSTIC_LABEL


# ---------------------------------------------------------------------------
# Reconciliation, moments, statistics
# ---------------------------------------------------------------------------

class TestReconciliation:
    @pytest.mark.parametrize("costs", [False, True])
    def test_daily_contributions_sum_to_the_simulators_return(self, costs):
        from execution.cost_model import TieredCostModel

        b = ta.synthetic_bundle(seed=3, n_days=400, reading_share=0.6,
                                cost_model=TieredCostModel() if costs else _ZeroCost())
        sim, m = b["sims"]["V3X"], b["market"]
        led = ta.trade_ledger(sim, m, b["regimes"]["V3X"], prr.VARIANTS["V3X"])
        assert len(led) == len(sim.trades) + len(sim.open_at_end)
        pnl = ta.position_daily_pnl(led, m, sim)
        eq = sim.daily["equity"]
        diff = (eq.diff() - pnl.sum(axis=1)).iloc[1:]
        # Exact up to float noise, with or without costs: the simulator records each
        # trade's entry and exit fee, and cash earns nothing.
        assert diff.abs().max() < 1e-6 * float(eq.iloc[0])

    def test_open_at_end_is_reported_and_marked_at_the_last_close(self):
        closes = [100, 100, 101, 102, 103]
        m = _market({"A": [60, 50, 50, 50, 50]}, {"A": closes})
        sim, regime, spec = _run(m, key="NONE")
        assert sim.trades == [] and len(sim.open_at_end) == 1
        p = sim.open_at_end[0]
        assert p["symbol"] == "A" and p["last_close"] == 103 and p["last_date"] == m.scores.index[-1]
        led = ta.trade_ledger(sim, m, regime, spec)
        assert led.iloc[0]["exit_reason"] == "open_at_end"
        assert led.iloc[0]["pnl"] == pytest.approx(p["shares"] * (103 - 100))


class TestMoments:
    def test_zero_inflation_predicts_the_observed_kurtosis(self):
        rng = np.random.RandomState(0)
        r = np.zeros(20_000)
        active = rng.rand(len(r)) < 0.1
        r[active] = rng.normal(0.0005, 0.01, active.sum())
        out = ta.moment_decomposition(pd.Series(r))
        assert out["active_share"] == pytest.approx(0.1, abs=0.01)
        pred, obs = out["zero_inflation_predicted_excess_kurtosis"], out["all_days"]["excess_kurtosis"]
        assert obs > 20  # a normal active book looks fat-tailed once mostly flat
        assert pred == pytest.approx(obs, rel=0.1)
        assert abs(out["active_days_only"]["excess_kurtosis"]) < 0.5

    def test_leave_worst_out_raises_skew(self):
        r = pd.Series([0.001] * 300 + [-0.2])
        rows = ta.moment_decomposition(r)["leave_worst_days_out"]
        assert rows[0]["k"] == 0 and rows[1]["k"] == 1
        assert rows[1]["skew"] > rows[0]["skew"]

    def test_empty_and_flat_series_are_none_not_zero(self):
        s = ta.series_stats(pd.Series([0.0] * 50))
        assert s["sharpe"] is None and s["psr_0"] is None
        assert ta.psr_zero(pd.Series([0.01, 0.02])) is None
        e = ta.series_stats(pd.Series(dtype=float))
        assert e["n_days"] == 0 and e["sharpe"] is None

    def test_psr_matches_the_library_single_trial_dsr_with_the_correction_on(self):
        from validation import metrics

        rng = np.random.RandomState(1)
        r = pd.Series(rng.normal(0.0004, 0.01, 1500))
        sr = float(metrics.sharpe_ratio(r, freq=252))
        with patch.object(metrics, "_single_trial_correction_enabled", return_value=True):
            ref = metrics.deflated_sharpe_ratio(sr_observed=sr, n_trials=1, sr_variance=0.0,
                                                skew=float(r.skew()), kurtosis=float(r.kurtosis()) + 3.0,
                                                n_observations=len(r), freq=252)
        assert ta.psr_zero(r) == pytest.approx(ref, rel=1e-9)


# ---------------------------------------------------------------------------
# Sensitivity table, family bundle, CLI
# ---------------------------------------------------------------------------

class TestSensitivityAndWiring:
    def test_table_has_every_toggle_and_honest_not_replayable_rows(self):
        b = ta.synthetic_bundle(seed=7, n_days=500, reading_share=0.5)
        sens = ta.rule_sensitivity(b["market"], b["regimes"], b["sim_kwargs"], base_key="V3X",
                                   sr_variance=0.01)
        names = [r["toggle"] for r in sens["rows"]]
        assert names[:len(ta.TOGGLES)] == [t for t, _ in ta.TOGGLES]
        nr = [r for r in sens["rows"] if r.get("not_replayable")]
        assert {r["toggle"] for r in nr} == {n for n, _ in ta.NOT_REPLAYABLE}
        assert all("sharpe" not in r for r in nr)  # never a guessed number
        base = sens["rows"][0]
        assert base["delta_sharpe"] == 0.0
        assert sens["label"] == ta.DIAGNOSTIC_LABEL
        atr_off = next(r for r in sens["rows"] if r["toggle"] == "atr_stop_off")
        assert atr_off["stop_exits"] == 0
        assert sens["regime_floor"] == pytest.approx(0.25)

    def test_regime_toggles_floor_measured_readings_only_and_clear_vetoes(self):
        idx = pd.bdate_range("2024-01-01", periods=4)
        r = prr.RegimeInputs(multiplier=pd.Series([np.nan, 0.1, 0.6, 0.2], index=idx),
                             block=pd.Series(True, index=idx), kill=pd.Series(True, index=idx))
        f = ta._floored(r, 0.25)
        assert np.isnan(f.multiplier.iloc[0])  # a missing reading is never floored up
        assert list(f.multiplier.iloc[1:]) == [0.25, 0.6, 0.25]
        v = ta._no_vetoes(r)
        assert not v.block.any() and not v.kill.any()
        assert r.block.all() and r.kill.all()  # the input is not mutated

    def test_tail_quantile_must_be_a_share(self):
        with pytest.raises(ValueError):
            ta.attribute_worst_trades(pd.DataFrame(), prr.VARIANTS["V3X"], tail_quantile=0.0)

    def test_family_bundle_exposes_the_simulator_inputs(self):
        from tests.test_refresh_validations import TestPaperRulesFamilyActiveSpan, _family_inputs

        closes, panel, dates = _family_inputs()
        out, _ = TestPaperRulesFamilyActiveSpan()._compute(closes, panel, dates)
        assert isinstance(out["market"], prr.ReplayMarket)
        assert set(out["regimes"]) == set(prr.VARIANTS)
        assert {"vol_target", "max_leverage", "max_position_weight",
                "max_portfolio_gross"} <= set(out["sim_kwargs"])

    def test_cli_help(self, capsys):
        with pytest.raises(SystemExit) as e:
            ta.main(["--help"])
        assert e.value.code == 0
        assert "in-sample" in capsys.readouterr().out.lower()

    def test_cli_synthetic_writes_json_and_markdown(self, tmp_path, capsys):
        assert ta.main(["--source", "synthetic", "--out-dir", str(tmp_path)]) == 0
        payload = json.loads((tmp_path / "synthetic_V3X_tail_attribution.json").read_text())
        assert payload["data_source"].startswith("SYNTHETIC")
        md = (tmp_path / "synthetic_V3X_tail_attribution.md").read_text()
        assert "IN-SAMPLE DIAGNOSTIC" in md and "not replayable" in md

    def test_cli_fmp_failure_exits_2_without_writing(self, tmp_path, capsys):
        with patch.object(ta, "fmp_bundle", side_effect=RuntimeError("no FMP_API_KEY")), \
                patch("scripts._bootstrap.bootstrap"):
            assert ta.main(["--source", "fmp", "--out-dir", str(tmp_path)]) == 2
        assert not any(tmp_path.iterdir())
        assert "no FMP_API_KEY" in capsys.readouterr().err


class TestFmpBundleSkipsLagSensitivity:
    def test_fmp_bundle_asks_the_family_to_skip_the_lag_sensitivity(self):
        """The FRED-lag check is two full HMM ensemble walk-forwards this tool never
        reads; fmp_bundle must not pay for them (and gets the same regimes either way:
        tests/test_refresh_validations.py::TestPaperRulesFamilyLagSensitivitySkip)."""
        import scripts.refresh_validations as rv

        closes = pd.DataFrame({"SPY": [1.0, 2.0]})
        fake = {"market": object(), "regimes": {}, "sim_kwargs": {}}
        with patch.object(rv, "_spy_plus_capped_universe", return_value=["SPY"]), \
                patch.object(rv, "_download_closes", return_value=closes), \
                patch.object(rv, "_compute_paper_rules_family", return_value=fake) as fam:
            out = ta.fmp_bundle("2005-01-01", "2026-11-25")
        assert fam.call_count == 1
        assert fam.call_args.kwargs == {"cache": True, "lag_sensitivity": False}
        assert out["universe_coverage"] == {"requested": 1, "downloaded": 1}
