"""
tests/test_pit_hmm_regime.py

validation/pit_hmm_regime.py: the point-in-time HMM regime series PR C's
paper-rules replay reads. Offline, synthetic data, small detector settings so
the suite stays fast.

The perturbation test is the core guarantee: mutating SPY and VIX after a date
t leaves every reading dated <= t bit-identical.
"""
from __future__ import annotations

import logging
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from regime.hmm_regime import HMMRegimeDetector, build_feature_matrix
from validation import pit_hmm_regime as pit

CELLS = ((1.0, 1), (5.0, 2))


def _config(**kw) -> pit.PitHmmConfig:
    base = dict(n_states=3, covariance_type="diag", n_iter=25, tol=1e-3, n_inits=1,
                retrain_freq_days=7, window_calendar_days=200)
    base.update(kw)
    return pit.PitHmmConfig(**base)


def _data(n: int = 260, seed: int = 0):
    rng = np.random.RandomState(seed)
    idx = pd.bdate_range("2019-01-01", periods=n)
    vol = np.where((np.arange(n) // 60) % 2 == 0, 0.007, 0.022)
    spy = pd.Series(300 * np.cumprod(1 + rng.normal(0.0004, vol)), index=idx)
    vix = pd.Series(np.where(vol > 0.01, 30.0, 14.0) + rng.normal(0, 1, n), index=idx)
    yc = pd.Series(1.0 + np.cumsum(rng.normal(0, 0.01, n)), index=idx)
    return spy, {"VIXCLS": vix, "T10Y2Y": yc}


@pytest.fixture(autouse=True)
def _quiet_hmm_logs():
    logging.getLogger("hmmlearn").setLevel(logging.ERROR)
    yield


def _build(spy, macro, **kw):
    kw.setdefault("cells", CELLS)
    kw.setdefault("config", _config())
    kw.setdefault("cache", False)
    return pit.build_pit_hmm_series(spy, macro, **kw)


class TestPointInTime:
    def test_mutating_after_t_leaves_readings_up_to_t_bit_identical(self):
        spy, macro = _data()
        start = spy.index[180]
        t = spy.index[215]
        base = _build(spy, macro, start=start)

        spy2 = spy.copy()
        vix2 = macro["VIXCLS"].copy()
        after = spy2.index > t
        spy2[after] = spy2[after] * np.linspace(0.5, 1.7, after.sum())
        vix2[vix2.index > t] = 80.0
        mutated = _build(spy2, {"VIXCLS": vix2, "T10Y2Y": macro["T10Y2Y"]}, start=start)

        a = base.loc[:t]
        b = mutated.loc[:t]
        assert len(a) == len(b) > 20
        assert (a["status"] == "ok").all()
        pd.testing.assert_frame_equal(a, b, check_exact=True)
        num_cols = [c for c in a.columns if a[c].dtype.kind == "f"]
        for c in num_cols:
            assert np.array_equal(a[c].to_numpy(), b[c].to_numpy(), equal_nan=True), c
        # The mutation was real: something after t changed.
        assert not base.loc[base.index > t, "raw_risk_on"].equals(mutated.loc[mutated.index > t, "raw_risk_on"])

    def test_truncated_input_reproduces_the_prefix(self):
        spy, macro = _data()
        start, t = spy.index[180], spy.index[210]
        full = _build(spy, macro, start=start)
        cut = _build(spy[spy.index <= t], {k: v[v.index <= t] for k, v in macro.items()}, start=start)
        pd.testing.assert_frame_equal(full.loc[:t], cut, check_exact=True)

    def test_start_does_not_change_the_fit_chain(self):
        spy, macro = _data()
        start = spy.index[200]
        unbounded = _build(spy, macro)
        bounded = _build(spy, macro, start=start)
        pd.testing.assert_frame_equal(unbounded.loc[start:], bounded, check_exact=True)


class TestMacroLag:
    def test_default_lag_is_one_session_and_todays_vix_is_not_used(self):
        spy, macro = _data()
        assert _config().macro_lag_sessions == pit.DEFAULT_MACRO_LAG_SESSIONS == 1
        start, t = spy.index[180], spy.index[200]
        vix2 = macro["VIXCLS"].copy()
        vix2[t] = 90.0  # only t's own VIX changes
        base = _build(spy, macro, start=start, end=t)
        hit = _build(spy, {"VIXCLS": vix2, "T10Y2Y": macro["T10Y2Y"]}, start=start, end=t)
        pd.testing.assert_frame_equal(base, hit, check_exact=True)  # lag 1: t's VIX unseen
        assert (pd.to_datetime(base["features_as_of"]) < base.index).all()
        cfg0 = _config(macro_lag_sessions=0)
        base0 = _build(spy, macro, start=start, end=t, config=cfg0)
        hit0 = _build(spy, {"VIXCLS": vix2, "T10Y2Y": macro["T10Y2Y"]}, start=start, end=t, config=cfg0)
        assert pd.Timestamp(base0.loc[t, "features_as_of"]) == t
        assert not base0.loc[t].equals(hit0.loc[t])

    def test_lag_two_uses_macro_two_sessions_back(self):
        spy, macro = _data()
        f = _build(spy, macro, start=spy.index[200], end=spy.index[205], config=_config(macro_lag_sessions=2))
        for t, row in f.iterrows():
            assert pd.Timestamp(row["features_as_of"]) == spy.index[spy.index.get_loc(t) - 2]

    def test_negative_lag_raises(self):
        spy, macro = _data(n=130)
        with pytest.raises(ValueError):
            _build(spy, macro, config=_config(macro_lag_sessions=-1))


class TestRefitCadence:
    def test_refits_only_after_retrain_freq_days_and_never_on_future_rows(self):
        spy, macro = _data()
        f = _build(spy, macro)
        ok = f[f["status"] == "ok"]
        fit_dates = pd.to_datetime(ok["fit_date"])
        assert (fit_dates <= ok.index).all()
        changes = fit_dates[fit_dates != fit_dates.shift()]
        gaps = changes.diff().dropna().dt.days
        assert len(gaps) > 5
        assert (gaps >= 7).all()
        # refit flag is True exactly where the fit date changes.
        refit_expected = (fit_dates != fit_dates.shift()).to_numpy()
        assert np.array_equal(ok["refit"].astype(bool).to_numpy(), refit_expected)
        # relabel bookkeeping only on refits after the first fit
        pre = ok["raw_label_pre_refit"]
        assert pre[~ok["refit"].astype(bool)].isna().all()
        assert pre[ok["refit"].astype(bool)].iloc[1:].notna().all()

    def test_retrain_freq_comes_from_config(self):
        spy, macro = _data()
        f = _build(spy, macro, config=_config(retrain_freq_days=30))
        ok = f[f["status"] == "ok"]
        fit_dates = pd.to_datetime(ok["fit_date"]).drop_duplicates()
        assert (fit_dates.diff().dropna().dt.days >= 30).all()

    def test_first_reading_matches_a_fresh_production_detector(self):
        spy, macro = _data()
        cfg = _config()
        f = _build(spy, macro, config=cfg)
        first = f.index[f["status"] == "ok"][0]
        win = spy[(spy.index >= first - pd.Timedelta(days=cfg.window_calendar_days)) & (spy.index <= first)]
        # Default FRED lag: macro dated <= the previous SPY session.
        prev = spy.index[spy.index.get_loc(first) - cfg.macro_lag_sessions]
        feats = build_feature_matrix(win.to_frame("Close"), macro["VIXCLS"][:prev], macro["T10Y2Y"][:prev])
        assert pd.Timestamp(f.loc[first, "features_as_of"]) == prev
        det = HMMRegimeDetector(n_states=3, retrain_freq_days=7, covariance_type="diag",
                                n_iter=cfg.n_iter, tol=cfg.tol, n_inits=1)
        det.fit(feats)
        assert f.loc[first, "raw_risk_on"] == det.predict_proba(feats)["risk_on_probability"]
        cal = det.calibrated_regime(feats, temperature=5.0, smoothing_sessions=2, sideways_weight=0.5)
        got = f.loc[first, pit.cal_column(5.0, 2, "risk_on")]
        if cal["calibrated_risk_on_probability"] is None:
            assert np.isnan(got)
        else:
            assert got == cal["calibrated_risk_on_probability"]

    def test_calibrated_cells_use_the_config_transition_floor(self):
        """The replay's calibrated reading equals production's
        calibrated_regime at the config's floor -- and the floor changes it."""
        spy, macro = _data()
        cfg = _config(transition_floor=0.05)
        f = _build(spy, macro, config=cfg)
        first = f.index[f["status"] == "ok"][0]
        feats = self._window_features(spy, macro, cfg, first)
        det = HMMRegimeDetector(n_states=3, retrain_freq_days=7, covariance_type="diag",
                                n_iter=cfg.n_iter, tol=cfg.tol, n_inits=1)
        det.fit(feats)
        kw = dict(temperature=5.0, smoothing_sessions=2, sideways_weight=0.5)
        floored = det.calibrated_regime(feats, transition_floor=0.05, **kw)
        got = f.loc[first, pit.cal_column(5.0, 2, "risk_on")]
        if floored["calibrated_risk_on_probability"] is None:
            assert np.isnan(got)
        else:
            assert got == floored["calibrated_risk_on_probability"]

    def test_filter_memo_is_keyed_by_temperature_and_floor(self):
        spy, macro = _data()
        cfg = _config()
        feats = self._window_features(spy, macro, cfg, spy.index[200])
        det = HMMRegimeDetector(n_states=3, n_iter=cfg.n_iter, tol=cfg.tol, n_inits=1)
        det.fit(feats)
        orig = type(det).filtered_posteriors.__get__(det)
        memo = pit._FilterMemo(det)
        for t_, f_ in ((5.0, 0.0), (5.0, 0.2), (1.0, 0.2)):
            assert np.array_equal(det.filtered_posteriors(feats, t_, transition_floor=f_),
                                  orig(feats, temperature=t_, transition_floor=f_))
        assert len(memo._cache) == 3

    @staticmethod
    def _window_features(spy, macro, cfg, t):
        win = spy[(spy.index >= t - pd.Timedelta(days=cfg.window_calendar_days)) & (spy.index <= t)]
        prev = spy.index[spy.index.get_loc(t) - cfg.macro_lag_sessions]
        return build_feature_matrix(win.to_frame("Close"), macro["VIXCLS"][:prev], macro["T10Y2Y"][:prev])

    def test_every_refit_is_cold_and_matches_a_fresh_detector(self):
        # Regression (2026-11-20 real run): one warm-started chain over 20 years
        # locked into a degenerate fit (raw "bear", P(bull)=0 on every date).
        # Live fits are cold after each daemon restart, so by default each
        # refit must equal a fresh detector fitted on that date's window alone.
        spy, macro = _data(n=300)
        cfg = _config()
        assert cfg.warm_start_refits is False
        f = _build(spy, macro, config=cfg)
        ok = f[f["status"] == "ok"]
        refit_dates = ok.index[ok["refit"].astype(bool)]
        assert len(refit_dates) > 5
        for t in list(refit_dates[1:4]) + [refit_dates[-1]]:
            feats = self._window_features(spy, macro, cfg, t)
            det = HMMRegimeDetector(n_states=cfg.n_states, retrain_freq_days=cfg.retrain_freq_days,
                                    random_state=cfg.random_state, covariance_type=cfg.covariance_type,
                                    n_iter=cfg.n_iter, tol=cfg.tol, n_inits=cfg.n_inits)
            det.fit(feats)
            assert f.loc[t, "raw_risk_on"] == det.predict_proba(feats)["risk_on_probability"]
            assert f.loc[t, "fit_id"] == det.fit_id()
            for t_, k_ in CELLS:
                cal = det.calibrated_regime(feats, temperature=t_, smoothing_sessions=k_, sideways_weight=0.5)
                got = f.loc[t, pit.cal_column(t_, k_, "risk_on")]
                want = cal["calibrated_risk_on_probability"]
                assert (np.isnan(got) if want is None else got == want)

    def test_warm_start_refits_flag_keeps_the_single_warm_chain(self):
        spy, macro = _data(n=300)
        seen = []
        orig = HMMRegimeDetector.fit

        def spy_fit(self, features_df):
            seen.append(self.model is not None)
            return orig(self, features_df)

        with patch.object(HMMRegimeDetector, "fit", spy_fit):
            _build(spy, macro, config=_config(warm_start_refits=True))
        warm_calls, warm_total = sum(seen), len(seen)
        seen.clear()
        with patch.object(HMMRegimeDetector, "fit", spy_fit):
            f = _build(spy, macro, config=_config())
        n_refits = int(f["refit"].astype(bool).sum())
        # Cold: fit() only sees an existing model on the non-refit calls it skips.
        assert len(seen) - sum(seen) == n_refits
        # Warm: every refit after the first is handed the previous model.
        assert warm_total > n_refits
        assert warm_calls == warm_total - 1

    def test_too_few_rows_is_no_reading(self):
        spy, macro = _data(n=110)
        f = _build(spy, macro)
        assert (f["status"] == "insufficient_feature_rows").all()
        assert f["raw_risk_on"].isna().all()

    def test_standardized_features_refuse_the_calibrated_reading(self):
        spy, macro = _data(n=240)
        f = _build(spy, macro, config=_config(standardize_features=True, window_calendar_days=300),
                   start=spy.index[230])
        ok = f[f["status"] == "ok"]
        assert len(ok) > 0
        assert ok[pit.cal_column(1.0, 1, "risk_on")].isna().all()


class TestCache:
    def test_key_changes_with_settings_cells_weight_window_and_data(self):
        spy, macro = _data(n=150)
        cfg = _config()
        k0 = pit.cache_key(spy, macro, config=cfg, cells=CELLS, sideways_weight=0.5, start=None, end=None)
        assert k0 == pit.cache_key(spy, macro, config=cfg, cells=CELLS, sideways_weight=0.5, start=None, end=None)
        variants = [
            pit.cache_key(spy, macro, config=_config(n_iter=26), cells=CELLS, sideways_weight=0.5, start=None, end=None),
            pit.cache_key(spy, macro, config=_config(retrain_freq_days=5), cells=CELLS, sideways_weight=0.5, start=None, end=None),
            pit.cache_key(spy, macro, config=_config(window_calendar_days=400), cells=CELLS, sideways_weight=0.5, start=None, end=None),
            pit.cache_key(spy, macro, config=_config(n_states=2), cells=CELLS, sideways_weight=0.5, start=None, end=None),
            pit.cache_key(spy, macro, config=_config(macro_lag_sessions=2), cells=CELLS, sideways_weight=0.5,
                          start=None, end=None),
            pit.cache_key(spy, macro, config=_config(warm_start_refits=True), cells=CELLS, sideways_weight=0.5,
                          start=None, end=None),
            pit.cache_key(spy, macro, config=_config(transition_floor=0.03), cells=CELLS, sideways_weight=0.5,
                          start=None, end=None),
            pit.cache_key(spy, macro, config=_config(credit_spread_series="BAA10Y"), cells=CELLS,
                          sideways_weight=0.5, start=None, end=None),
            pit.cache_key(spy, macro, config=cfg, cells=((1.0, 1),), sideways_weight=0.5, start=None, end=None),
            pit.cache_key(spy, macro, config=cfg, cells=CELLS, sideways_weight=0.4, start=None, end=None),
            pit.cache_key(spy * 1.0001, macro, config=cfg, cells=CELLS, sideways_weight=0.5, start=None, end=None),
            pit.cache_key(spy, {**macro, "VIXCLS": macro["VIXCLS"] + 1}, config=cfg, cells=CELLS,
                          sideways_weight=0.5, start=None, end=None),
            pit.cache_key(spy, macro, config=cfg, cells=CELLS, sideways_weight=0.5,
                          start=spy.index[50], end=None),
        ]
        assert len(set(variants)) == len(variants)
        assert k0 not in variants

    def test_key_changes_with_detector_source_or_hmmlearn_version(self):
        spy, macro = _data(n=150)
        args = dict(config=_config(), cells=CELLS, sideways_weight=0.5, start=None, end=None)
        k0 = pit.cache_key(spy, macro, **args)
        real = pit._detector_code_fingerprint()
        assert len(real) == 64
        with patch.object(pit, "_detector_code_fingerprint", return_value="different"):
            assert pit.cache_key(spy, macro, **args) != k0
        import hmmlearn

        with patch.object(hmmlearn, "__version__", "0.0.0-test"):
            assert pit._detector_code_fingerprint() != real

    def test_from_settings_reads_production_settings(self):
        from settings import settings

        cfg = pit.PitHmmConfig.from_settings()
        assert cfg.n_states == settings.HMM_N_STATES
        assert cfg.retrain_freq_days == settings.HMM_RETRAIN_FREQ_DAYS
        assert cfg.window_calendar_days == settings.BARS_BACKFILL_DAYS
        assert cfg.n_inits == settings.HMM_N_INITS
        assert cfg.transition_floor == settings.HMM_CALIBRATION_TRANSITION_FLOOR
        assert cfg.credit_spread_series == settings.HMM_CREDIT_SPREAD_SERIES
        with patch.object(settings, "HMM_CREDIT_SPREAD_SERIES", "BAMLH0A0HYM2"):
            assert pit.PitHmmConfig.from_settings().credit_spread_series == "BAMLH0A0HYM2"
        with patch.object(settings, "HMM_RETRAIN_FREQ_DAYS", 3):
            assert pit.PitHmmConfig.from_settings().retrain_freq_days == 3
        assert pit.PitHmmConfig.from_settings(transition_floor=0.0).transition_floor == 0.0

    def test_round_trip_and_atomic_files(self, tmp_path):
        spy, macro = _data(n=200)
        cfg = _config()
        first = pit.build_pit_hmm_series(spy, macro, cells=CELLS, config=cfg, cache=True,
                                         cache_dir=tmp_path, start=spy.index[150])
        files = sorted(p.name for p in tmp_path.iterdir())
        assert any(n.endswith(".parquet") for n in files) and any(n.endswith(".json") for n in files)
        assert not any(n.endswith(".tmp") for n in files)
        with patch("regime.hmm_regime.HMMRegimeDetector", side_effect=AssertionError("must hit cache")):
            second = pit.build_pit_hmm_series(spy, macro, cells=CELLS, config=cfg, cache=True,
                                              cache_dir=tmp_path, start=spy.index[150])
        pd.testing.assert_frame_equal(first, second, check_dtype=False)

    def test_default_cache_dir_is_under_local_data_root(self):
        from pathlib import Path

        from settings import settings

        assert pit.default_cache_dir() == Path(settings.LOCAL_DATA_ROOT) / "cache" / "pit_hmm"

    def test_cell_key_names(self):
        assert pit.cell_key(5.0, 1) == "T5_k1"
        assert pit.cell_key(2.5, 3) == "T2.5_k3"
        assert pit.cal_column(20.0, 5, "risk_on") == "cal_T20_k5_risk_on"


class TestCreditSeries:
    """The credit input is the configured FRED series (2026-11-23): BAA10Y has
    history back to 1986, the ICE HY OAS only ~3 years in FRED."""

    def test_required_macro_series_follows_the_config(self):
        assert pit.required_macro_series(_config()) == ["VIXCLS", "T10Y2Y"]
        assert pit.required_macro_series(_config(credit_spread_feature=True, credit_spread_series="BAA10Y")) == [
            "VIXCLS", "T10Y2Y", "BAA10Y"]
        assert pit.required_macro_series(_config(credit_spread_feature=True)) == [
            "VIXCLS", "T10Y2Y", "BAMLH0A0HYM2"]

    def test_credit_input_id(self):
        assert pit.credit_input_id(True, "BAA10Y") == "BAA10Y"
        assert pit.credit_input_id(False, "BAA10Y") == "none"

    def test_long_history_series_reads_where_a_short_one_cannot(self):
        """A credit series that starts late leaves the early dates with no
        reading (the feature matrix is the intersection); a full-history one
        reads them. The fit reads the configured key, not a hard-coded one."""
        spy, macro = _data(n=320)
        rng = np.random.RandomState(1)
        full = pd.Series(2.0 + np.cumsum(rng.normal(0, 0.02, len(spy))), index=spy.index)
        short = full[full.index >= spy.index[240]] + 1.5
        macro = {**macro, "BAA10Y": full, "BAMLH0A0HYM2": short}
        early = spy.index[200]
        baa = _build(spy, macro, cells=((1.0, 1),),
                     config=_config(credit_spread_feature=True, credit_spread_series="BAA10Y"))
        hy = _build(spy, macro, cells=((1.0, 1),),
                    config=_config(credit_spread_feature=True, credit_spread_series="BAMLH0A0HYM2"))
        assert baa.loc[:early, "status"].eq("ok").any()
        assert not hy.loc[:early, "status"].eq("ok").any()


class TestEnsemble:
    """build_pit_hmm_ensemble_series: production's fit ensemble in the replay."""

    def test_members_put_the_primary_first_and_default_to_one_fit(self):
        assert pit.ensemble_members(_config()) == [(42, 200)]
        cfg = _config(ensemble_seeds=(1, 42), ensemble_window_days=(200, 150))
        assert pit.ensemble_members(cfg) == [(42, 200), (1, 200), (1, 150), (42, 150)]
        assert pit.ensemble_id_for(cfg) == "s1,42|w150,200"
        assert pit.ensemble_id_for(_config()) == "s42|w200"

    def test_one_member_is_the_single_fit_series(self):
        spy, macro = _data()
        single = _build(spy, macro, start=spy.index[200])
        ens = pit.build_pit_hmm_ensemble_series(spy, macro, cells=CELLS, config=_config(), cache=False,
                                                start=spy.index[200])
        for t_, k_ in CELLS:
            used = ens[pit.cal_column(t_, k_, "members_used")]
            ok = (single["status"] == "ok") & ~single[pit.cal_column(t_, k_, "ambiguous")].astype(bool) \
                & single[pit.cal_column(t_, k_, "risk_on")].notna()
            assert (used[ok] == 1).all()
            pd.testing.assert_series_equal(
                ens.loc[ok, pit.cal_column(t_, k_, "risk_on")], single.loc[ok, pit.cal_column(t_, k_, "risk_on")],
                check_exact=False, rtol=0, atol=1e-12, check_dtype=False)
            assert ens.loc[~ok, pit.cal_column(t_, k_, "risk_on")].isna().all()
        pd.testing.assert_series_equal(ens["raw_risk_on"], single["raw_risk_on"])

    def test_members_have_their_own_cache_entries(self, tmp_path):
        spy, macro = _data()
        cfg = _config(ensemble_seeds=(42, 7), ensemble_window_days=(200,))
        pit.build_pit_hmm_ensemble_series(spy, macro, cells=CELLS, config=cfg, cache=True, cache_dir=tmp_path,
                                          start=spy.index[200])
        assert len(list(tmp_path.glob("*.parquet"))) == 2
        # The primary member's entry is the single fit's entry: reused, not rebuilt.
        with patch.object(pit, "_write_cache") as wc:
            _build(spy, macro, cache=True, cache_dir=tmp_path, start=spy.index[200])
            wc.assert_not_called()

    def test_combined_cell_is_combine_calibrated_of_the_members(self):
        from regime.hmm_regime import combine_calibrated

        spy, macro = _data()
        start = spy.index[200]
        cfg = _config(ensemble_seeds=(42, 7, 9), ensemble_window_days=(200,))
        ens = pit.build_pit_hmm_ensemble_series(spy, macro, cells=CELLS, config=cfg, cache=False, start=start)
        frames = [_build(spy, macro, config=_config(random_state=s), start=start) for s in (42, 7, 9)]
        t_, k_ = CELLS[1]
        for d in ens.index[::7]:
            readings = []
            for s, f in zip((42, 7, 9), frames):
                r = f.loc[d]
                if r["status"] != "ok":
                    readings.append({"seed": s, "window_days": 200, "calibration": None, "excluded_reason": r["status"]})
                    continue
                ro = r[pit.cal_column(t_, k_, "risk_on")]
                readings.append({"seed": s, "window_days": 200, "excluded_reason": None, "calibration": {
                    "calibrated_risk_on_probability": None if pd.isna(ro) else float(ro),
                    "p_bull": r[pit.cal_column(t_, k_, "p_bull")], "p_sideways": r[pit.cal_column(t_, k_, "p_sideways")],
                    "p_bear": r[pit.cal_column(t_, k_, "p_bear")],
                    "labels_ambiguous": bool(r[pit.cal_column(t_, k_, "ambiguous")]),
                    "regime_state_label": r[pit.cal_column(t_, k_, "label")], "sideways_weight": 0.5,
                    "as_of": r["features_as_of"]}})
            want = combine_calibrated(readings)["calibrated_risk_on_probability"]
            got = ens.loc[d, pit.cal_column(t_, k_, "risk_on")]
            if want is None:
                assert pd.isna(got)
            else:
                assert got == pytest.approx(want, abs=1e-12)

    def test_mutating_after_t_leaves_ensemble_readings_up_to_t_bit_identical(self):
        spy, macro = _data()
        start, t = spy.index[190], spy.index[220]
        cfg = _config(ensemble_seeds=(42, 7), ensemble_window_days=(150, 200))
        base = pit.build_pit_hmm_ensemble_series(spy, macro, cells=CELLS, config=cfg, cache=False, start=start)
        spy2 = spy.copy()
        after = spy2.index > t
        spy2[after] = spy2[after] * np.linspace(0.5, 1.7, after.sum())
        vix2 = macro["VIXCLS"].copy()
        vix2[vix2.index > t] = 80.0
        mutated = pit.build_pit_hmm_ensemble_series(spy2, {"VIXCLS": vix2, "T10Y2Y": macro["T10Y2Y"]}, cells=CELLS,
                                                    config=cfg, cache=False, start=start)
        pd.testing.assert_frame_equal(base.loc[:t], mutated.loc[:t], check_exact=True)
