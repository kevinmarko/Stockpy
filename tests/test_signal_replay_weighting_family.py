"""Offline tests for the dynamic signal-weight replay validation (workstream C).

Plan: ``.claude/dynamic_signal_weights_implementation_plan.md`` section 5.

Covers the per-module raw-score recombination (must equal a direct aggregate()
replay under the static weights), the panel memo key (must change with the
weight vector), the point-in-time multiplier schedule (lookahead perturbation:
mutate everything after date d, rows up to d are bit-identical), and the paired
block bootstrap. Fixture data only; no network.
"""
from __future__ import annotations

import copy
from contextlib import contextmanager
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

import scripts.refresh_validations as rv
from validation import dynamic_weights_replay as dwr
from validation.paired_bootstrap import MIN_OBS, paired_block_bootstrap

from tests.test_validation_signal_replay import _mock_store, _synthetic_closes


def _liquid_volume(tickers, first_date, last_date, *, force=False):
    return pd.DataFrame(100e6, index=pd.bdate_range("1998-01-01", "2030-12-31"), columns=list(tickers))


@pytest.fixture(autouse=True)
def _liquid_dollar_volume(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every name trades $100M a day, so these tests never open the bar store
    (the floor is tested in test_validation_liquidity_floor_capped_tier.py)."""
    import scripts.refresh_validations as rv

    monkeypatch.setattr(rv, "_load_dollar_volume", _liquid_volume)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _replay_inputs():
    closes = _synthetic_closes(["SPY", "AAA", "BBB", "CCC"], n_days=700)
    ohlcv = {}
    for t in ("AAA", "BBB"):
        c = closes[t]
        ohlcv[t] = pd.DataFrame({"Open": c * 0.999, "High": c * 1.01, "Low": c * 0.99,
                                 "Close": c, "Volume": 1e6})
    return closes, ohlcv


def _patched(fn, closes, ohlcv):
    store = _mock_store(closes.index)
    sectors = {"AAA": "Technology", "BBB": "Energy", "CCC": "Technology"}
    with patch("data.historical_store.HistoricalStore", return_value=store), \
            patch("scripts.refresh_validations._load_ticker_sectors", return_value=sectors), \
            patch("scripts.refresh_validations._download_ohlcv", return_value=ohlcv), \
            patch("scripts.refresh_validations._load_dollar_volume", _liquid_volume):
        return fn(closes)


@pytest.fixture(scope="module")
def replay_panel():
    closes, ohlcv = _replay_inputs()
    panel = _patched(rv._compute_signal_replay_panel, closes, ohlcv)
    return closes, ohlcv, panel


@pytest.fixture(scope="module")
def _family_bundle_once(replay_panel):
    """``_compute_weighting_family`` on the module's replay, computed ONCE (four tests
    read it; each used to recompute the whole replay panel and the bootstraps, ~2.5 s
    apiece). It runs on ``replay_panel``'s own panel, so the panel is not rebuilt
    either."""
    closes, ohlcv, panel = replay_panel
    with patch.object(rv, "_compute_signal_replay_panel", return_value=panel):
        return _patched(rv._compute_weighting_family, closes, ohlcv)


@pytest.fixture
def family_bundle(_family_bundle_once):
    """A private deep copy per test: no test can leak a mutation into another."""
    return copy.deepcopy(_family_bundle_once)


def _synthetic_module_panel(n_dates=220, n_tickers=24, seed=7):
    """Three modules over a synthetic universe: one predictive, one anti-predictive,
    one noise. Built from the (future) forward return, which is legitimate for
    FABRICATING test data; the schedule under test must not read the future."""
    rng = np.random.RandomState(seed)
    idx = pd.bdate_range("2021-01-04", periods=n_dates)
    cols = [f"T{i:02d}" for i in range(n_tickers)]
    closes = pd.DataFrame(100.0 * np.exp(np.cumsum(rng.normal(0, 0.01, (n_dates, n_tickers)), axis=0)),
                          index=idx, columns=cols)
    fwd = closes.shift(-10) / closes - 1.0
    z = (fwd - fwd.mean(axis=1).values[:, None]) / (fwd.std(axis=1).values[:, None] + 1e-9)
    noise = lambda: pd.DataFrame(rng.normal(0, 1, fwd.shape), index=idx, columns=cols)  # noqa: E731
    good = (0.4 * z.fillna(0.0) + 0.6 * noise()).clip(-1, 1) * 0.5
    bad = (-0.4 * z.fillna(0.0) + 0.6 * noise()).clip(-1, 1) * 0.5
    junk = noise().clip(-1, 1) * 0.5
    module_raw = {"good": good, "bad": bad, "junk": junk}
    return module_raw, closes, {"good": 20.0, "bad": 20.0, "junk": 20.0}


# ---------------------------------------------------------------------------
# Recombination == direct replay
# ---------------------------------------------------------------------------
class TestRecombination:
    def test_static_recombination_equals_the_direct_replay(self, replay_panel):
        _, _, panel = replay_panel
        assert len(panel.raw_scores) > 100
        assert set(panel.module_raw) == set(panel.module_weights)
        static = dwr.combine_scores(panel.module_raw, panel.module_weights,
                                    valid=panel.close_valid, override=panel.score_override)
        assert static.notna().equals(panel.raw_scores.notna())
        assert float((static - panel.raw_scores).abs().max().max()) < 1e-9

    def test_unit_multipliers_reproduce_the_static_score(self, replay_panel):
        _, _, panel = replay_panel
        ones = pd.DataFrame(1.0, index=panel.raw_scores.index, columns=list(panel.module_weights))
        w = dwr.apply_schedule_to_weights(panel.module_weights, ones)
        dyn = dwr.combine_scores(panel.module_raw, w, valid=panel.close_valid,
                                 override=panel.score_override)
        assert float((dyn - panel.raw_scores).abs().max().max()) < 1e-9

    def test_a_different_weight_vector_changes_the_score(self, replay_panel):
        _, _, panel = replay_panel
        halved = {m: w * 0.5 for m, w in panel.module_weights.items()}
        s = dwr.combine_scores(panel.module_raw, halved, valid=panel.close_valid,
                               override=panel.score_override)
        assert float((s - panel.raw_scores).abs().max().max()) > 1e-3

    def test_static_book_equals_the_existing_adapter_book(self, replay_panel):
        closes, ohlcv, panel = replay_panel
        _X, _y, pre = _patched(rv._build_signal_replay_adapter, closes, ohlcv)
        rets = pd.DataFrame({t: panel.returns[t].reindex(panel.raw_scores.index) for t in panel.tickers})
        book = dwr.top_half_book(panel.raw_scores, rets, panel.spy_close)
        assert np.array_equal(book["gross"].to_numpy(), pre["SignalReplay_TopHalf"].to_numpy())
        assert (book["turnover"] >= 0).all()

    def test_combine_handles_nan_override_and_invalid(self):
        idx = pd.bdate_range("2022-01-03", periods=3)
        raw = {"a": pd.DataFrame([[0.5, np.nan], [np.nan, -1.0], [1.0, 1.0]], index=idx, columns=["X", "Y"])}
        override = pd.DataFrame([[np.nan, np.nan], [np.nan, np.nan], [50.0, np.nan]], index=idx, columns=["X", "Y"])
        valid = pd.DataFrame([[True, True], [True, True], [True, False]], index=idx, columns=["X", "Y"])
        out = dwr.combine_scores(raw, {"a": 40.0}, valid=valid, override=override)
        assert out.loc[idx[0], "X"] == pytest.approx(70.0)
        assert out.loc[idx[0], "Y"] == pytest.approx(50.0)      # NaN contributes 0
        assert out.loc[idx[1], "Y"] == pytest.approx(10.0)
        assert out.loc[idx[2], "X"] == pytest.approx(50.0)      # override wins (and clip 90 -> irrelevant)
        assert np.isnan(out.loc[idx[2], "Y"])                   # no close -> NaN
        clipped = dwr.combine_scores(raw, {"a": 400.0})
        assert clipped.max().max() == 100.0 and clipped.min().min() == 0.0


# ---------------------------------------------------------------------------
# Memo key
# ---------------------------------------------------------------------------
class TestPanelMemoKey:
    def test_key_changes_with_the_weight_vector(self):
        import settings as settings_module

        closes = _synthetic_closes(["SPY", "AAA"], n_days=50)
        k0 = rv._signal_replay_panel_key(closes)
        assert k0 == rv._signal_replay_panel_key(closes.copy())
        altered = dict(settings_module.settings.SIGNAL_WEIGHTS)
        name = next(iter(altered))
        altered[name] = altered[name] + 1.0
        with patch.object(settings_module.settings, "SIGNAL_WEIGHTS", altered):
            k1 = rv._signal_replay_panel_key(closes)
        assert k1 != k0
        assert rv._signal_replay_panel_key(closes * 1.01) != k0

    def test_memo_recomputes_when_the_weights_change_inside_a_run_scope(self):
        import settings as settings_module

        closes = _synthetic_closes(["SPY", "AAA"], n_days=50)
        calls = []
        altered = dict(settings_module.settings.SIGNAL_WEIGHTS)
        altered[next(iter(altered))] += 1.0
        with patch.object(rv, "_compute_signal_replay_panel", side_effect=lambda c: calls.append(1)):
            with rv.signal_replay_panel_memo():
                rv._signal_replay_panel(closes)
                rv._signal_replay_panel(closes)
                assert len(calls) == 1
                with patch.object(settings_module.settings, "SIGNAL_WEIGHTS", altered):
                    rv._signal_replay_panel(closes)
                assert len(calls) == 2


# ---------------------------------------------------------------------------
# Point-in-time schedule
# ---------------------------------------------------------------------------
class TestDynamicSchedule:
    def test_schedule_moves_and_ranks_good_above_bad(self):
        module_raw, closes, base = _synthetic_module_panel()
        sched = dwr.build_dynamic_schedule(module_raw, closes, base, horizon=10, window=60)
        last = sched.iloc[-1]
        assert sched.shape == (len(closes), 3)
        assert last["good"] > last["bad"]
        assert sched.min().min() >= 0.25 - 1e-12 and sched.max().max() <= 1.25 + 1e-12
        assert (sched.iloc[:10] == 1.0).all().all()  # no matured evidence yet: neutral gate -> 1.0

    def test_schedule_up_to_d_ignores_everything_after_d(self):
        module_raw, closes, base = _synthetic_module_panel()
        cut = 150
        d = closes.index[cut]
        base_sched = dwr.build_dynamic_schedule(module_raw, closes, base, horizon=10, window=60)

        closes2 = closes.copy()
        closes2.iloc[cut + 1:] = closes2.iloc[cut + 1:] * np.random.RandomState(1).uniform(0.5, 2.0, closes2.iloc[cut + 1:].shape)
        raw2 = {m: f.copy() for m, f in module_raw.items()}
        for f in raw2.values():
            f.iloc[cut + 1:] = np.random.RandomState(2).uniform(-0.5, 0.5, f.iloc[cut + 1:].shape)
        mutated = dwr.build_dynamic_schedule(raw2, closes2, base, horizon=10, window=60)

        pd.testing.assert_frame_equal(mutated.loc[:d], base_sched.loc[:d], check_exact=True)
        assert not mutated.loc[closes.index[cut + 30]:].equals(base_sched.loc[closes.index[cut + 30]:])

    def test_pinned_and_disabled_modules_stay_at_one(self):
        module_raw, closes, base = _synthetic_module_panel()
        sched = dwr.build_dynamic_schedule(module_raw, closes, base, disabled=["junk"], horizon=10, window=60)
        assert (sched["junk"] == 1.0).all()

    def test_neutral_gate_is_factor_one(self):
        from signals.dynamic_weights import gate_factor

        assert gate_factor(dwr.NEUTRAL_GATE["verdict"], bool(dwr.NEUTRAL_GATE["proxy"])) == 1.0


# ---------------------------------------------------------------------------
# Paired block bootstrap
# ---------------------------------------------------------------------------
class TestPairedBlockBootstrap:
    def _series(self, n=400, seed=0):
        idx = pd.bdate_range("2020-01-01", periods=n)
        return pd.Series(np.random.RandomState(seed).normal(0.0004, 0.01, n), index=idx)

    def test_identical_series_give_a_zero_interval(self):
        a = self._series()
        r = paired_block_bootstrap(a, a.copy(), n_resamples=500)
        assert r["ci_low_daily"] == 0.0 and r["ci_high_daily"] == 0.0
        assert r["mean_diff_daily"] == 0.0
        assert r["excludes_zero"] is False
        assert r["significant_underperformance"] is False

    def test_constant_positive_difference_excludes_zero(self):
        a = self._series()
        r = paired_block_bootstrap(a + 0.001, a, n_resamples=500)
        assert r["ci_low_daily"] == pytest.approx(0.001) and r["ci_high_daily"] == pytest.approx(0.001)
        assert r["excludes_zero"] is True and r["significant_outperformance"] is True
        assert r["ci_low_annualized"] == pytest.approx(0.001 * 252)
        neg = paired_block_bootstrap(a - 0.001, a, n_resamples=500)
        assert neg["significant_underperformance"] is True

    def test_deterministic_for_a_seed_and_noise_includes_zero(self):
        a, b = self._series(seed=1), self._series(seed=2)
        r1 = paired_block_bootstrap(a, b, n_resamples=2000, seed=11)
        r2 = paired_block_bootstrap(a, b, n_resamples=2000, seed=11)
        assert r1 == r2
        assert r1["ci_low_daily"] < r1["mean_diff_daily"] < r1["ci_high_daily"]
        assert r1["n_resamples"] == 2000 and r1["block_len"] == 20
        assert r1["excludes_zero"] is False  # two independent noise series: no real difference

    def test_too_few_days_returns_none_not_a_number(self):
        a = self._series(n=MIN_OBS - 1)
        r = paired_block_bootstrap(a, a * 0.9)
        assert r["ci_low_daily"] is None and r["mean_diff_daily"] is None and r["reason"]

    def test_nan_days_are_dropped_pairwise(self):
        a = self._series()
        b = a.copy()
        b.iloc[:50] = np.nan
        r = paired_block_bootstrap(a, b, n_resamples=200)
        assert r["n"] == len(a) - 50


# ---------------------------------------------------------------------------
# Family wiring
# ---------------------------------------------------------------------------
class TestFamilyWiring:
    def test_registry_entries_and_universe(self):
        for sid in (rv.WEIGHTING_FAMILY_ID, rv.WEIGHTING_STATIC_ID, rv.WEIGHTING_DYNAMIC_ID):
            fn, turnover, universe = rv.STRATEGY_REGISTRY[sid]
            assert turnover == rv.STRATEGY_REGISTRY["signal_replay_balanced_blend"][1]
            assert universe == rv.STRATEGY_REGISTRY["signal_replay_balanced_blend"][2]
        assert rv.STRATEGY_REGISTRY[rv.WEIGHTING_FAMILY_ID][0].__name__ == "_weighting_adapter_family"

    def test_family_end_to_end_on_a_small_replay(self, family_bundle):
        bundle = family_bundle
        ablation_trials = {v["trial"] for v in rv.WEIGHTING_ABLATION_TRIALS.values()}
        assert set(bundle["returns"]) == ({"SignalReplay_Static_TopHalf", "SignalReplay_DynamicIC_TopHalf"}
                                          | ablation_trials)
        diag = bundle["diagnostics"]
        # 3 names < the 15-name IC floor: the IC is undefined, the neutral gate is
        # factor 1.0, so the dynamic book must equal the static one exactly.
        s = bundle["returns"]["SignalReplay_Static_TopHalf"]
        d = bundle["returns"]["SignalReplay_DynamicIC_TopHalf"]
        assert np.array_equal(s.to_numpy(), d.to_numpy())
        prim = diag["primary_bootstrap_net_of_measured_turnover"]
        assert prim["ci_low_daily"] == 0.0 and prim["ci_high_daily"] == 0.0 and prim["n"] > 100
        assert diag["bootstrap"] == {"block_len": 20, "n_resamples": 5000, "seed": rv.WEIGHTING_BOOTSTRAP_SEED}
        assert diag["excluded_modules"] == sorted(rv._REPLAY_EXCLUDED_MODULES)
        assert any("IC-only" in n for n in diag["scope_notes"])

    def test_adapter_returns_a_strategy_fn_with_the_requested_trials(self, replay_panel, family_bundle):
        closes, _ohlcv, _panel = replay_panel
        bundle = family_bundle
        with patch.object(rv, "_weighting_family", return_value=bundle):
            X, y, fn = rv.STRATEGY_REGISTRY[rv.WEIGHTING_FAMILY_ID][0](closes, {})
            assert len(X) == len(y) > 100
            trials = fn(X, y, X, y)
            assert [t["params"] for t in trials] == ["SignalReplay_Static_TopHalf", "SignalReplay_DynamicIC_TopHalf"]
            # Each trial is charged what its own book trades (2026-12-28).
            measured = bundle["diagnostics"]["mean_daily_turnover"]
            assert [t["turnover"] for t in trials] == pytest.approx([measured["static"], measured["dynamic_ic"]])
            assert fn.weighting_diagnostics["params"]["horizon_days"] == 10
            _X, _y, one = rv.STRATEGY_REGISTRY[rv.WEIGHTING_STATIC_ID][0](closes, {})
            assert [t["params"] for t in one(X, y, X, y)] == ["SignalReplay_Static_TopHalf"]

    def test_short_window_returns_empty(self):
        closes, ohlcv = _replay_inputs()
        X, y, pre = _patched(rv._build_weighting_adapter("family"), closes.iloc[:500], ohlcv)
        assert X.empty and y.empty and pre == {}


# ---------------------------------------------------------------------------
# Module-ablation trials (score_rewards_extension_2026_11.md)
# ---------------------------------------------------------------------------
class TestModuleAblation:
    def test_pre_registered_trials(self):
        assert {k: v["factors"] for k, v in rv.WEIGHTING_ABLATION_TRIALS.items()} == {
            "ablate_xsec": {"cross_sectional_momentum": 0.0},
            "ablate_xsec_rs": {"cross_sectional_momentum": 0.0, "relative_strength": 0.0},
            "half_xsec": {"cross_sectional_momentum": 0.5},
        }

    def test_the_replay_panel_carries_both_ablated_modules(self, replay_panel):
        _, _, panel = replay_panel
        assert {"cross_sectional_momentum", "relative_strength"} <= set(panel.module_weights)

    def test_ablated_weights_scale_only_the_named_modules(self):
        base = {"cross_sectional_momentum": 15.0, "relative_strength": 10.0, "aroon_trend": 15.0}
        out = rv._ablated_weights(base, {"cross_sectional_momentum": 0.5})
        assert out == {"cross_sectional_momentum": 7.5, "relative_strength": 10.0, "aroon_trend": 15.0}
        assert base["cross_sectional_momentum"] == 15.0  # input not mutated

    def test_missing_module_fails_closed(self):
        with pytest.raises(RuntimeError, match="not in the replayed panel"):
            rv._ablated_weights({"aroon_trend": 15.0}, {"cross_sectional_momentum": 0.0})

    def test_zero_weight_removes_exactly_that_modules_contribution(self, replay_panel):
        _, _, panel = replay_panel
        w = rv._ablated_weights(panel.module_weights, {"cross_sectional_momentum": 0.0})
        ablated = dwr.combine_scores(panel.module_raw, w)
        static = dwr.combine_scores(panel.module_raw, panel.module_weights)
        raw = panel.module_raw["cross_sectional_momentum"].reindex_like(static)
        contrib = np.where(np.isfinite(raw.to_numpy(float)), raw.to_numpy(float), 0.0) \
            * panel.module_weights["cross_sectional_momentum"]
        unclamped = static.to_numpy() - contrib
        inside = (static.to_numpy() > 0) & (static.to_numpy() < 100) & (unclamped > 0) & (unclamped < 100)
        assert inside.any()
        assert np.allclose(ablated.to_numpy()[inside], unclamped[inside], atol=1e-9)

    def test_family_diagnostics_carry_one_ci_per_ablation(self, family_bundle):
        bundle = family_bundle
        abl = bundle["diagnostics"]["ablation"]
        assert set(abl) == set(rv.WEIGHTING_ABLATION_TRIALS)
        for key, d in abl.items():
            assert d["factors"] == rv.WEIGHTING_ABLATION_TRIALS[key]["factors"]
            assert d["primary_bootstrap_net_of_measured_turnover"]["n"] > 100
            assert d["mean_daily_turnover"] >= 0.0
            trial = rv.WEIGHTING_ABLATION_TRIALS[key]["trial"]
            assert trial in bundle["net_returns"]

    def test_single_trial_registry_entries(self, replay_panel, family_bundle):
        closes, _ohlcv, _panel = replay_panel
        bundle = family_bundle
        blend = rv.STRATEGY_REGISTRY["signal_replay_balanced_blend"]
        with patch.object(rv, "_weighting_family", return_value=bundle):
            for key, spec in rv.WEIGHTING_ABLATION_TRIALS.items():
                fn, turnover, universe = rv.STRATEGY_REGISTRY[spec["registry_id"]]
                assert turnover == blend[1] and universe == blend[2]
                X, y, strat = fn(closes, {})
                assert [t["params"] for t in strat(X, y, X, y)] == [spec["trial"]]
            # the family keeps its original two trials
            X, y, fam = rv.STRATEGY_REGISTRY[rv.WEIGHTING_FAMILY_ID][0](closes, {})
            assert [t["params"] for t in fam(X, y, X, y)] == [
                "SignalReplay_Static_TopHalf", "SignalReplay_DynamicIC_TopHalf"]


# ---------------------------------------------------------------------------
# Fast schedule == the per-date recomputation it replaced
# ---------------------------------------------------------------------------
# _reference_schedule is build_dynamic_schedule as it was before the
# precomputed-IC rewrite (2026-11-21), kept verbatim (names qualified) so the
# rewrite stays provably equivalent: for every date it re-slices the long panel
# and calls the live module_ic_stats. The only addition is the
# _shared_closes_prep() context around its date loop (a pure-function memo, below).
from typing import Dict, Iterable, Mapping, Optional  # noqa: E402

from signals import dynamic_weights as dw  # noqa: E402


@contextmanager
def _shared_closes_prep():
    """Share the closes preparation inside each live ``module_ic_stats`` call.

    ``module_ic_stats`` prepares the SAME closes slice once for its thin-cross-section
    check and once more per module inside ``daily_ic_series`` (``_usable_closes``, then
    ``_forward_returns`` on its result): 4-5 identical preparations per date, about
    a quarter of the reference's run time. Both helpers are pure functions of their
    arguments, so while this context is active each remembers its last call (arguments
    compared by value; results handed out as copies, so no caller can alias another's
    frame). Only that preparation is shared: the per-module pivot, the rank IC and every
    record still come from the live ``module_ic_stats`` on every date.
    ``build_dynamic_schedule`` binds its own references to these helpers at import, so
    the fast path under test never sees the memo."""
    orig_usable, orig_fwd = dw._usable_closes, dw._forward_returns
    last_usable: list = []
    last_fwd: list = []

    def usable(closes, as_of, min_cross_section):
        if not isinstance(closes, pd.DataFrame):
            return orig_usable(closes, as_of, min_cross_section)
        if last_usable:
            c0, a0, m0, out0 = last_usable[0]
            if a0 == as_of and m0 == min_cross_section and c0.equals(closes):
                return out0.copy()
        out = orig_usable(closes, as_of, min_cross_section)
        last_usable[:] = [(closes.copy(), as_of, min_cross_section, out.copy())]
        return out

    def forward(closes, horizon):
        if not isinstance(closes, pd.DataFrame):
            return orig_fwd(closes, horizon)
        if last_fwd:
            c0, h0, out0 = last_fwd[0]
            if h0 == horizon and c0.equals(closes):
                return out0.copy()
        out = orig_fwd(closes, horizon)
        last_fwd[:] = [(closes.copy(), horizon, out.copy())]
        return out

    with patch.object(dw, "_usable_closes", usable), patch.object(dw, "_forward_returns", forward):
        yield


def _reference_schedule(
    module_raw: Mapping[str, pd.DataFrame],
    closes: pd.DataFrame,
    base_weights: Mapping[str, float],
    *,
    disabled: Iterable[str] = (),
    horizon: int = 10,
    window: int = 60,
    min_multiplier: float = 0.25,
    max_multiplier: float = dw.MAX_MULTIPLIER,
    ema_alpha: float = dw.EMA_ALPHA,
    dates: Optional[pd.DatetimeIndex] = None,
) -> pd.DataFrame:
    """Smoothed multiplier per module for every replay date (dates x modules).

    Point-in-time: the row for date ``d`` is computed from panel rows dated
    ``<= d`` and closes dated ``<= d`` only. The panel slice handed to
    ``module_ic_stats`` is the last ``window + horizon + 5`` replay dates up to
    ``d`` -- a superset of the matured window the stats use, so the result is
    identical to passing the full history while staying linear in length.
    """
    modules = list(base_weights)
    disabled = list(disabled or ())
    first = next(iter(module_raw.values()))
    all_dates = first.index
    if dates is None:
        dates = all_dates
    pos = {d: i for i, d in enumerate(all_dates)}
    span = int(window) + int(horizon) + dwr._SLICE_SLACK
    mult_rows: Dict[pd.Timestamp, Dict[str, float]] = {}
    prior: Dict[str, float] = {}
    with _shared_closes_prep():
        for d in dates:
            i = pos[d]
            lo = max(0, i + 1 - span)
            panel = dwr._long_slice(module_raw, lo, i + 1)
            c = closes.loc[all_dates[lo]:d]
            ic = dw.module_ic_stats(panel, c, horizon, window, as_of=d, modules=modules)
            evidence = {m: {"gate": dict(dwr.NEUTRAL_GATE), "ic": ic.get(m) or {}} for m in modules}
            proposed = dw.compute_weight_multipliers(
                evidence, base_weights, disabled=disabled,
                min_multiplier=min_multiplier, max_multiplier=max_multiplier,
            )
            row: Dict[str, float] = {}
            for m in modules:
                rec = proposed[m]
                raw = float(rec["multiplier"])
                if rec["pinned"]:
                    sm = 1.0
                else:
                    p = prior.get(m)
                    sm = raw if p is None else ema_alpha * raw + (1.0 - ema_alpha) * p
                    sm = max(min_multiplier, min(max_multiplier, sm))
                row[m] = float(sm)
            prior = row
            mult_rows[d] = row
    return pd.DataFrame.from_dict(mult_rows, orient="index", columns=modules).reindex(dates)


def _assert_schedules_match(fast, ref):
    assert list(fast.columns) == list(ref.columns) and fast.index.equals(ref.index)
    a, b = fast.to_numpy(float), ref.to_numpy(float)
    assert np.array_equal(np.isnan(a), np.isnan(b))
    # Daily ICs are summed over a different column set (the reference pivots the
    # module's symbols present in each slice), so allow float rounding only.
    assert np.nanmax(np.abs(a - b)) < 1e-9


def _messy_panel(seed=11):
    """Synthetic panel with the edge cases the rewrite must reproduce: an
    inactive stretch (unavailable), constant-score days (undefined), a thin
    cross-section day, missing closes and a half-empty holiday-like row."""
    module_raw, closes, base = _synthetic_module_panel(n_dates=260, n_tickers=24, seed=seed)
    module_raw = {m: f.copy() for m, f in module_raw.items()}
    closes = closes.copy()
    module_raw["junk"].iloc[30:90] = np.nan            # inactive stretch
    module_raw["bad"].iloc[100:112] = 0.25              # constant scores -> undefined days
    module_raw["good"].iloc[120, 8:] = np.nan           # thin cross-section (8 names < 15)
    closes.iloc[140, :20] = np.nan                       # half-empty row, dropped by _usable_closes
    closes.iloc[150:160, 3] = np.nan                     # one name missing closes
    closes.iloc[:40, :12] = np.nan                       # 12 < 15 names: no usable row -> thin_only
    module_raw["flat"] = module_raw["good"] * 0.0 + 0.1  # every day constant -> status undefined
    module_raw["extra_unweighted"] = module_raw["good"] * 0.5
    base = dict(base, missing_module=10.0, flat=5.0)     # missing_module: weighted but never in the panel
    return module_raw, closes, base


class TestFastScheduleEquivalence:
    @pytest.mark.parametrize("horizon,window", [(10, 60), (10, 120), (5, 30), (1, 20)])
    def test_matches_reference_on_the_clean_panel(self, horizon, window):
        # The panel is as long as this (horizon, window)'s slice span plus 90 dates: the
        # ramp-up from nothing matured, then 90 dates in the steady state where the
        # per-date slice has truncated at ``window + horizon + 5`` replay dates. (A fixed
        # 240 made the short windows compare 200+ identical-regime dates.)
        n_dates = window + horizon + dwr._SLICE_SLACK + 90
        module_raw, closes, base = _synthetic_module_panel(n_dates=n_dates)
        fast = dwr.build_dynamic_schedule(module_raw, closes, base, horizon=horizon, window=window)
        ref = _reference_schedule(module_raw, closes, base, horizon=horizon, window=window)
        _assert_schedules_match(fast, ref)
        assert not (fast == 1.0).all().all()  # the comparison is not trivially all-neutral

    @pytest.mark.parametrize("horizon,window", [(10, 60), (5, 30)])
    def test_matches_reference_on_edge_cases(self, horizon, window):
        module_raw, closes, base = _messy_panel()
        kw = dict(horizon=horizon, window=window, disabled=["junk"])
        _assert_schedules_match(dwr.build_dynamic_schedule(module_raw, closes, base, **kw),
                                _reference_schedule(module_raw, closes, base, **kw))

    def test_matches_reference_on_a_date_subset(self):
        module_raw, closes, base = _messy_panel(seed=3)
        dates = closes.index[40:200:3]
        kw = dict(horizon=10, window=60, dates=dates)
        _assert_schedules_match(dwr.build_dynamic_schedule(module_raw, closes, base, **kw),
                                _reference_schedule(module_raw, closes, base, **kw))

    def test_matches_reference_when_closes_start_later_than_the_panel(self):
        module_raw, closes, base = _synthetic_module_panel(n_dates=200)
        late = closes.iloc[25:]
        _assert_schedules_match(dwr.build_dynamic_schedule(module_raw, late, base, horizon=10, window=60),
                                _reference_schedule(module_raw, late, base, horizon=10, window=60))

    def test_edge_panel_exercises_every_status(self):
        module_raw, closes, base = _messy_panel()
        seen = set()
        with _shared_closes_prep():
            for i in range(0, len(closes.index), 5):
                lo = max(0, i + 1 - (60 + 10 + dwr._SLICE_SLACK))
                d = closes.index[i]
                st = dw.module_ic_stats(dwr._long_slice(module_raw, lo, i + 1), closes.loc[closes.index[lo]:d],
                                        10, 60, as_of=d, modules=list(base))
                seen |= {v["status"] for v in st.values()}
        assert seen == {"unavailable", "immature", "undefined", "ok"}

    def test_ic_records_match_module_ic_stats_on_the_last_date(self):
        """The per-module record the fast path builds for date d equals the live
        module_ic_stats on the reference slice (statuses and numbers)."""
        module_raw, closes, base = _messy_panel(seed=5)
        horizon, window = 10, 60
        i = len(closes.index) - 1
        span = window + horizon + dwr._SLICE_SLACK
        lo = max(0, i + 1 - span)
        d = closes.index[i]
        ref = dw.module_ic_stats(dwr._long_slice(module_raw, lo, i + 1), closes.loc[closes.index[lo]:d],
                                 horizon, window, as_of=d, modules=list(base))
        usable = dw._usable_closes(closes, None, dw.MIN_CROSS_SECTION)
        pre = dwr._precompute_daily_ic(module_raw, usable, horizon, dw.MIN_CROSS_SECTION)
        assert ref["missing_module"]["status"] == "unavailable" and "missing_module" not in pre
        assert ref["flat"]["status"] == "undefined"
        for m in ("good", "bad", "junk", "flat"):
            p = pre[m]
            b = len(usable.index[usable.index <= d]) - 1
            sel = np.flatnonzero((p["rp"] >= lo) & (p["rp"] <= i) & (p["upos"] <= b - horizon))
            rec = dw._fill_ic_record(dw._base_ic_record(horizon, window),
                                     pd.Series(p["ic"][sel], index=closes.index[p["rp"][sel]]), window, horizon)
            assert rec["status"] == ref[m]["status"]
            for k in ("n_days", "n_matured_days", "n_undefined_days"):
                assert rec[k] == ref[m][k], (m, k)
            for k in ("mean_ic", "t_nw", "t_naive"):
                assert rec[k] == pytest.approx(ref[m][k], abs=1e-12), (m, k)


def test_misaligned_module_frame_fails_closed():
    module_raw, closes, base = _synthetic_module_panel(n_dates=120)
    module_raw = dict(module_raw, junk=module_raw["junk"].iloc[:100])
    with pytest.raises(ValueError, match="frame index differs"):
        dwr.build_dynamic_schedule(module_raw, closes, base, horizon=10, window=60)


@pytest.mark.parametrize("which", ["closes", "panel"])
def test_intraday_timestamps_fail_closed(which):
    module_raw, closes, base = _synthetic_module_panel(n_dates=120)
    if which == "closes":
        closes = closes.copy()
        closes.index = closes.index + pd.Timedelta(hours=16)
    else:
        module_raw = {m: f.set_axis(f.index + pd.Timedelta(hours=16)) for m, f in module_raw.items()}
    with pytest.raises(ValueError, match="midnight dates"):
        dwr.build_dynamic_schedule(module_raw, closes, base, horizon=10, window=60)
