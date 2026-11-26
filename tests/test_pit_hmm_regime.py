"""
tests/test_pit_hmm_regime.py

validation/pit_hmm_regime.py: the point-in-time HMM regime series PR C's
paper-rules replay reads. Offline, synthetic data, small detector settings so
the suite stays fast.

The perturbation test is the core guarantee: mutating SPY and VIX after a date
t leaves every reading dated <= t bit-identical.

Cost model (why the file is shaped the way it is). A replay is a sequential walk
over the dates: ~1 s of EM fits plus, for every RECORDED date, one forward-filter
pass per distinct calibration temperature (``regime.hmm_regime.filtered_posteriors``,
a per-row Python loop; ~80% of a full build). So the file saves time in three
ways that do not change what any test asserts:

* ``shared_builds`` memoizes ``pit.build_pit_hmm_series`` for ``cache=False``
  calls, so a series that several tests build with the SAME inputs, config, cells,
  start and end is built once per worker. The memo key is a sha256 of the input
  arrays' bytes plus the repr of every other argument, and a hit returns a deep
  copy, so a hit is only ever the very frame the real call would have produced
  (builds are deterministic: ``random_state`` is fixed and the walk is sequential).
  Tests that need a REAL run (a patched ``fit``, the on-disk cache, a mutated
  input) do not request the fixture or pass ``cache=True``, which bypasses it.
* ``cells=()`` where a test never reads a ``cal_*`` column (the calibrated pass is
  skipped; every other column is bit-identical to the same build with cells).
* ``end=`` where a test only reads rows dated <= some date: the walk is
  sequential and never reads a row after the date it is on, so stopping it early
  changes no reading it already produced. The INPUT arrays are untouched (a
  perturbation test still mutates every row after ``t``).
"""
from __future__ import annotations

import hashlib
import logging
from typing import Any, Dict, List, Optional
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


def _series_bytes(s: pd.Series) -> bytes:
    return (np.asarray(pd.DatetimeIndex(s.index).asi8, dtype=np.int64).tobytes()
            + np.asarray(s.to_numpy(dtype=float), dtype=np.float64).tobytes())


class _MemoizedBuilds:
    """``pit.build_pit_hmm_series`` with an exact result memo (see the module
    docstring). Never memoizes a ``cache=True`` call (the on-disk cache is what
    those tests exercise) or a ``config=None`` call (it would read live settings).
    The memo key does not trust ``pit.cache_key`` (that is under test in
    ``TestCache``): it hashes the raw inputs itself."""

    def __init__(self, real, store: Dict[str, pd.DataFrame]) -> None:
        self._real = real
        self._store = store

    @staticmethod
    def _key(spy_close, macro, kw) -> Optional[str]:
        config = kw.get("config")
        if config is None:
            return None
        h = hashlib.sha256()
        h.update(_series_bytes(spy_close))
        for name in sorted(macro):
            h.update(name.encode("utf-8"))
            h.update(_series_bytes(macro[name]))
        start, end = kw.get("start"), kw.get("end")
        h.update(repr((
            config,
            tuple((float(t), int(k)) for t, k in kw.get("cells", pit.DEFAULT_CALIBRATION_GRID)),
            float(kw.get("sideways_weight", pit.PRE_REGISTERED_SIDEWAYS_WEIGHT)),
            None if start is None else pd.Timestamp(start),
            None if end is None else pd.Timestamp(end),
        )).encode("utf-8"))
        return h.hexdigest()

    def __call__(self, spy_close, macro, **kw):
        key = None if kw.get("cache") else self._key(spy_close, macro, kw)
        if key is None:
            return self._real(spy_close, macro, **kw)
        if key not in self._store:
            self._store[key] = self._real(spy_close, macro, **kw)
        return self._store[key].copy(deep=True)


@pytest.fixture(scope="module")
def _build_memo_store() -> Dict[str, pd.DataFrame]:
    # Only holds frames; every build runs inside a test body, i.e. after the
    # root conftest's per-test isolation fixtures are active.
    return {}


@pytest.fixture
def shared_builds(monkeypatch, _build_memo_store):
    """Route ``pit.build_pit_hmm_series`` (and so the ensemble's member builds)
    through the module's exact memo for this test."""
    monkeypatch.setattr(pit, "build_pit_hmm_series",
                        _MemoizedBuilds(pit.build_pit_hmm_series, _build_memo_store))


# xdist_group: the memo is per worker, so keep the tests that share a build on
# one worker under `--dist loadgroup` (same pattern as tests/test_train_lgbm.py).
# TestPointInTime and TestRefitCadence share the default 260-session series;
# TestEnsemble has its own group so one worker is not left with the whole file.
@pytest.mark.xdist_group("pit_hmm_regime_series")
class TestPointInTime:
    def test_mutating_after_t_leaves_readings_up_to_t_bit_identical(self, shared_builds):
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
        # Positive control: the readings are real values that move with their last
        # input row (not underflowed to exactly 0.0/1.0, where a leaked row would
        # change nothing and this test could not see it). The default one-session
        # macro lag makes the feature matrix end at the session BEFORE t (t's own
        # close is dropped by the join), so change that last row's close and the
        # reading at t must change. `end=t` stops the walk; fits only (cells=()).
        assert 0.0 < base.loc[t, "raw_risk_on"] < 1.0
        prev = spy.index[spy.index.get_loc(t) - 1]
        assert pd.Timestamp(base.loc[t, "features_as_of"]) == prev
        spy3 = spy.copy()
        spy3[prev] = spy3[prev] * 0.9
        at_t = _build(spy3, macro, start=start, end=t, cells=())
        assert at_t.index[-1] == t
        assert at_t.loc[t, "raw_risk_on"] != base.loc[t, "raw_risk_on"]

    @pytest.mark.parametrize("lag", [0, 1, 2])
    def test_feature_inputs_never_include_rows_after_the_step(self, lag):
        """Input-side lookahead guard. At the walk step for date ``t`` the feature
        matrix builder must be handed SPY closes dated <= t (exactly ending at t)
        and macro dated <= the session ``lag`` sessions back. Recorded at the
        ``build_feature_matrix`` seam, so it catches any peek of future rows (even
        one row) whether or not it would have moved a posterior; the perturbation
        tests above only see a leak that changes a reading. ``fit`` raises, so each
        step is a ``fit_predict_failed`` no-reading and the walk costs milliseconds.

        This runs the real ``build_pit_hmm_series`` (no ``shared_builds`` memo: a
        memo hit would skip the seam), uncached, with the two seams patched."""
        import regime.hmm_regime as hmm

        # 140 sessions are enough: every walk step is checked and fit never runs.
        spy, macro = _data(n=140)
        real_bfm = hmm.build_feature_matrix
        calls: List[Dict[str, Any]] = []

        def recording_bfm(spy_price_df, *args, **kwargs):
            macro_max = {}
            for i, s in enumerate(args):
                if isinstance(s, pd.Series):
                    macro_max[f"arg{i}"] = s.index.max() if len(s) else None
            for name, s in kwargs.items():
                if isinstance(s, pd.Series):
                    macro_max[name] = s.index.max() if len(s) else None
            calls.append({"close_max": spy_price_df.index.max(), "macro_max": macro_max})
            return real_bfm(spy_price_df, *args, **kwargs)

        with patch.object(hmm, "build_feature_matrix", recording_bfm), \
                patch.object(HMMRegimeDetector, "fit", side_effect=RuntimeError("no fit needed")) as fit:
            f = _build(spy, macro, cells=(), config=_config(macro_lag_sessions=lag))
        assert fit.called  # the patched seam was the one the walk used
        assert (f["status"].str.startswith("fit_predict_failed")
                | f["status"].eq("insufficient_feature_rows")).all()
        # one feature-matrix call per walked session, in order
        assert len(calls) == len(spy.index) == len(f)
        saw_macro = checked_equal = 0
        for pos, (t, call) in enumerate(zip(spy.index, calls)):
            assert call["close_max"] == t, (t, call["close_max"])
            for name, mx in call["macro_max"].items():
                if mx is None:  # no macro row old enough yet (pos < lag)
                    assert pos < lag
                    continue
                saw_macro += 1
                limit = spy.index[pos - lag]
                assert mx <= limit, (t, name, mx, limit)
                checked_equal += int(mx == limit)
        # Not vacuous: macro was seen on most steps, and (the synthetic macro has a
        # row for every session) the cut is exactly the lagged session.
        assert saw_macro >= 2 * (len(spy.index) - lag)
        assert checked_equal == saw_macro

    def test_truncated_input_reproduces_the_prefix(self, shared_builds):
        spy, macro = _data()
        start, t = spy.index[180], spy.index[210]
        full = _build(spy, macro, start=start)
        cut = _build(spy[spy.index <= t], {k: v[v.index <= t] for k, v in macro.items()}, start=start)
        pd.testing.assert_frame_equal(full.loc[:t], cut, check_exact=True)

    def test_start_does_not_change_the_fit_chain(self, shared_builds):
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


@pytest.mark.xdist_group("pit_hmm_regime_series")
class TestRefitCadence:
    def test_refits_only_after_retrain_freq_days_and_never_on_future_rows(self, shared_builds):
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
        # Only fit_date is read: no calibrated cells needed (cells=() skips the
        # forward-filter pass that is most of a build's cost).
        f = _build(spy, macro, config=_config(retrain_freq_days=30), cells=())
        ok = f[f["status"] == "ok"]
        fit_dates = pd.to_datetime(ok["fit_date"]).drop_duplicates()
        assert len(fit_dates) > 3  # several refits, so the gap check below is not vacuous
        assert (fit_dates.diff().dropna().dt.days >= 30).all()

    def test_first_reading_matches_a_fresh_production_detector(self, shared_builds):
        spy, macro = _data()
        cfg = _config()
        f = _build(spy, macro, config=cfg)
        first = f.index[f["status"] == "ok"][0]
        # Scope: the first reading's calibrated risk-on is exactly 0.0 by
        # construction (see test_calibrated_cells_use_the_config_transition_floor),
        # so this test cannot see a temperature, smoothing or floor mistake in the
        # calibrated columns; it pins the raw reading, the feature window and the
        # macro lag at the first fit. test_every_refit_is_cold_and_matches_a_fresh_detector
        # (later refits, every calibrated column) covers temperature/smoothing.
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
        # Only the first ~30 sessions of readings are needed, and only the (5, 2)
        # cell is read. Every refit is cold, so on each refit date a fresh
        # detector on that date's window reproduces the replay's fit (the check
        # test_every_refit_is_cold_and_matches_a_fresh_detector pins).
        f = _build(spy, macro, config=cfg, cells=((5.0, 2),), end=spy.index[150])
        ok = f[f["status"] == "ok"]
        refit_dates = ok.index[ok["refit"].astype(bool)]
        assert len(refit_dates) >= 5
        kw = dict(temperature=5.0, smoothing_sessions=2, sideways_weight=0.5)
        col = pit.cal_column(5.0, 2, "risk_on")
        floor_changed_a_reading = 0
        for t in refit_dates:
            feats = self._window_features(spy, macro, cfg, t)
            det = HMMRegimeDetector(n_states=3, retrain_freq_days=7, covariance_type="diag",
                                    n_iter=cfg.n_iter, tol=cfg.tol, n_inits=1)
            det.fit(feats)
            floored = det.calibrated_regime(feats, transition_floor=0.05, **kw)
            unfloored = det.calibrated_regime(feats, transition_floor=0.0, **kw)
            got = f.loc[t, col]
            want = floored["calibrated_risk_on_probability"]
            if want is None:
                assert np.isnan(got)
            else:
                assert got == want
                other = unfloored["calibrated_risk_on_probability"]
                floor_changed_a_reading += int(other is not None and other != want)
        # The first reading alone cannot tell a floored fit from an unfloored one
        # (both read exactly 0.0 there); later refit dates can. Without this the
        # test passes even when the replay ignores the config's floor.
        assert floor_changed_a_reading >= 1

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

    def test_every_refit_is_cold_and_matches_a_fresh_detector(self, shared_builds):
        # Regression (2026-11-20 real run): one warm-started chain over 20 years
        # locked into a degenerate fit (raw "bear", P(bull)=0 on every date).
        # Live fits are cold after each daemon restart, so by default each
        # refit must equal a fresh detector fitted on that date's window alone.
        # (The default 260-session series, shared with the other tests: it has 28
        # refits, the check only needs > 5 and compares refits 1-3 and the last.)
        # Every calibrated column of both cells (not only risk_on: a swapped
        # p_bull/p_bear or a wrong label would leave risk_on intact) is compared,
        # and so is one NON-refit date read through the first compared refit's fit.
        spy, macro = _data()
        cfg = _config()
        assert cfg.warm_start_refits is False
        f = _build(spy, macro, config=cfg)
        ok = f[f["status"] == "ok"]
        refit_dates = ok.index[ok["refit"].astype(bool)]
        assert len(refit_dates) > 5
        compared: List[pd.Timestamp] = []
        non_refit_checked = 0

        def check_cell_columns(d, feats, det):
            for t_, k_ in CELLS:
                cal = det.calibrated_regime(feats, temperature=t_, smoothing_sessions=k_, sideways_weight=0.5,
                                            transition_floor=cfg.transition_floor)
                ro = cal["calibrated_risk_on_probability"]
                for fld, want in (("risk_on", ro), ("risk_score", cal.get("risk_score")),
                                  ("p_bear", cal.get("p_bear")), ("p_bull", cal.get("p_bull")),
                                  ("p_sideways", cal.get("p_sideways"))):
                    got = f.loc[d, pit.cal_column(t_, k_, fld)]
                    assert (np.isnan(got) if want is None else got == want), (d, t_, k_, fld, got, want)
                got_label = f.loc[d, pit.cal_column(t_, k_, "label")]
                want_label = cal.get("regime_state_label") if ro is not None else None
                assert (got_label is None) if want_label is None else got_label == want_label, (d, t_, k_)
                got_amb = f.loc[d, pit.cal_column(t_, k_, "ambiguous")]
                assert bool(got_amb) == bool(cal.get("labels_ambiguous")), (d, t_, k_)

        for t in list(refit_dates[1:4]) + [refit_dates[-1]]:
            feats = self._window_features(spy, macro, cfg, t)
            det = HMMRegimeDetector(n_states=cfg.n_states, retrain_freq_days=cfg.retrain_freq_days,
                                    random_state=cfg.random_state, covariance_type=cfg.covariance_type,
                                    n_iter=cfg.n_iter, tol=cfg.tol, n_inits=cfg.n_inits)
            det.fit(feats)
            raw = det.predict_proba(feats)
            assert f.loc[t, "raw_risk_on"] == raw["risk_on_probability"]
            assert f.loc[t, "raw_label"] == raw["regime_state_label"]
            assert f.loc[t, "fit_id"] == det.fit_id()
            check_cell_columns(t, feats, det)
            compared.append(t)
            # A non-refit date on this fit: the replay keeps the fit (the retrain
            # gate holds) and reads the NEW window through it, so a fresh detector
            # fitted on t's window and read on that later window must agree.
            later = ok.index[(ok.index > t) & ~ok["refit"].astype(bool).to_numpy()
                             & (ok["fit_date"] == f.loc[t, "fit_date"]).to_numpy()]
            if non_refit_checked == 0 and len(later):
                d = later[min(2, len(later) - 1)]
                assert not bool(f.loc[d, "refit"]) and f.loc[d, "fit_id"] == det.fit_id()
                feats_d = self._window_features(spy, macro, cfg, d)
                assert f.loc[d, "raw_risk_on"] == det.predict_proba(feats_d)["risk_on_probability"]
                check_cell_columns(d, feats_d, det)
                compared.append(d)
                non_refit_checked += 1
        assert non_refit_checked == 1
        # Not saturated: some compared posterior column holds a value strictly
        # between 0 and 1, so the comparisons above can see a temperature,
        # smoothing or label mistake (all-0/1 posteriors agree under any of them).
        posterior_cols = [pit.cal_column(t_, k_, fld) for t_, k_ in CELLS
                          for fld in ("risk_on", "risk_score", "p_bear", "p_bull", "p_sideways")]
        interior = f.loc[compared, posterior_cols]
        assert ((interior > 0) & (interior < 1)).any().any()

    def test_warm_start_refits_flag_keeps_the_single_warm_chain(self):
        spy, macro = _data()
        # Only fit() call patterns are asserted: no calibrated cells (cells=()),
        # and ~10 refits (> 5 asserted below) are plenty to show the warm chain
        # is handed the previous model on every call after the first.
        end = spy.index[170]
        seen = []
        orig = HMMRegimeDetector.fit

        def spy_fit(self, features_df):
            seen.append(self.model is not None)
            return orig(self, features_df)

        with patch.object(HMMRegimeDetector, "fit", spy_fit):
            _build(spy, macro, config=_config(warm_start_refits=True), cells=(), end=end)
        warm_calls, warm_total = sum(seen), len(seen)
        seen.clear()
        with patch.object(HMMRegimeDetector, "fit", spy_fit):
            f = _build(spy, macro, config=_config(), cells=(), end=end)
        n_refits = int(f["refit"].astype(bool).sum())
        assert n_refits > 5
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
        # Only `status` at dates <= early is read: no calibrated cells, and the
        # walk stops at `early` (the inputs still carry the short series' late start).
        baa = _build(spy, macro, cells=(), end=early,
                     config=_config(credit_spread_feature=True, credit_spread_series="BAA10Y"))
        hy = _build(spy, macro, cells=(), end=early,
                    config=_config(credit_spread_feature=True, credit_spread_series="BAMLH0A0HYM2"))
        assert baa.loc[:early, "status"].eq("ok").any()
        assert not hy.loc[:early, "status"].eq("ok").any()


@pytest.mark.xdist_group("pit_hmm_regime_ensemble")
class TestEnsemble:
    """build_pit_hmm_ensemble_series: production's fit ensemble in the replay."""

    def test_members_put_the_primary_first_and_default_to_one_fit(self):
        assert pit.ensemble_members(_config()) == [(42, 200)]
        cfg = _config(ensemble_seeds=(1, 42), ensemble_window_days=(200, 150))
        assert pit.ensemble_members(cfg) == [(42, 200), (1, 200), (1, 150), (42, 150)]
        assert pit.ensemble_id_for(cfg) == "s1,42|w150,200"
        assert pit.ensemble_id_for(_config()) == "s42|w200"

    def test_one_member_is_the_single_fit_series(self, shared_builds):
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

    def test_logs_one_start_and_one_done_line_per_member(self, caplog):
        """Progress: each member is a minutes-long walk-forward on real history."""
        cfg = _config(ensemble_seeds=(42, 7), ensemble_window_days=(200, 150))
        empty = pd.DataFrame({"status": pd.Series(dtype=object)})
        with patch.object(pit, "build_pit_hmm_series", return_value=empty), \
                caplog.at_level(logging.INFO, logger=pit.__name__):
            pit.build_pit_hmm_ensemble_series(pd.Series(dtype=float), {}, cells=(), config=cfg, cache=False)
        msgs = [r.getMessage() for r in caplog.records if r.name == pit.__name__]
        starts = [m for m in msgs if m.endswith(": start.")]
        dones = [m for m in msgs if " done in " in m]
        assert len(starts) == len(dones) == 4
        assert starts[0].startswith("pit_hmm_regime: ensemble member 1/4 (seed 42, 200-day window")
        assert dones[-1].startswith("pit_hmm_regime: ensemble member 4/4 done in ")

    def test_members_have_their_own_cache_entries(self, tmp_path):
        spy, macro = _data()
        cfg = _config(ensemble_seeds=(42, 7), ensemble_window_days=(200,))
        # Cache keys depend on the arguments, not on the series' length or the grid,
        # so one cell and a short walk exercise the same two entries.
        kw = dict(cells=((1.0, 1),), start=spy.index[200], end=spy.index[215])
        pit.build_pit_hmm_ensemble_series(spy, macro, config=cfg, cache=True, cache_dir=tmp_path, **kw)
        assert len(list(tmp_path.glob("*.parquet"))) == 2
        # The primary member's entry is the single fit's entry: reused, not rebuilt.
        with patch.object(pit, "_write_cache") as wc:
            _build(spy, macro, cache=True, cache_dir=tmp_path, **kw)
            wc.assert_not_called()

    def test_combined_cell_is_combine_calibrated_of_the_members(self, shared_builds):
        from regime.hmm_regime import combine_calibrated

        spy, macro = _data()
        start = spy.index[200]
        cfg = _config(ensemble_seeds=(42, 7, 9), ensemble_window_days=(200,))
        ens = pit.build_pit_hmm_ensemble_series(spy, macro, cells=CELLS, config=cfg, cache=False, start=start)
        frames = [_build(spy, macro, config=_config(random_state=s), start=start) for s in (42, 7, 9)]
        t_, k_ = CELLS[1]

        def col(fld):
            return pit.cal_column(t_, k_, fld)

        def same(got, want):
            if want is None:
                return got is None or pd.isna(got)
            return got == pytest.approx(want, abs=1e-12)

        # A p_bull/p_bear swap in the combine leaves risk_on (1 - risk_score) intact,
        # so the two must differ somewhere for the per-column checks below to see it.
        assert (ens[col("p_bull")] - ens[col("p_bear")]).abs().max() > 1e-6
        assert (ens[col("members_used")] > 0).any()
        n_read = 0
        for d in ens.index[::7]:
            readings = []
            for s, f in zip((42, 7, 9), frames):
                r = f.loc[d]
                if r["status"] != "ok":
                    readings.append({"seed": s, "window_days": 200, "calibration": None, "excluded_reason": r["status"]})
                    continue
                ro = r[col("risk_on")]
                readings.append({"seed": s, "window_days": 200, "excluded_reason": None, "calibration": {
                    "calibrated_risk_on_probability": None if pd.isna(ro) else float(ro),
                    "p_bull": r[col("p_bull")], "p_sideways": r[col("p_sideways")],
                    "p_bear": r[col("p_bear")],
                    "labels_ambiguous": bool(r[col("ambiguous")]),
                    "regime_state_label": r[col("label")], "sideways_weight": 0.5,
                    "as_of": r["features_as_of"]}})
            comb = combine_calibrated(readings)
            for fld, want in (("risk_on", comb["calibrated_risk_on_probability"]), ("risk_score", comb["risk_score"]),
                              ("p_bull", comb["p_bull"]), ("p_sideways", comb["p_sideways"]),
                              ("p_bear", comb["p_bear"])):
                assert same(ens.loc[d, col(fld)], want), (d, fld, ens.loc[d, col(fld)], want)
            assert same(ens.loc[d, col("label")], comb["regime_state_label"]), d
            assert bool(ens.loc[d, col("ambiguous")]) == bool(comb["labels_ambiguous"]), d
            assert ens.loc[d, col("members_used")] == comb["members_used"], d
            n_read += int(comb["members_used"] > 0)
        assert n_read >= 3  # real combined readings were compared, not only refusals

    def test_mutating_after_t_leaves_ensemble_readings_up_to_t_bit_identical(self):
        spy, macro = _data()
        start, t = spy.index[190], spy.index[220]
        # The walk stops 5 sessions after t: only rows <= t are compared, and a
        # row's reading never depends on a later walk step. The INPUTS keep the
        # whole mutated future (every row after t), which is the perturbation.
        end = spy.index[225]
        # Same four members as before, but the 200-day window is listed first so
        # the PRIMARY member (whose fit the raw_* columns come from) is one that
        # actually fits: the 150-day window never has the 100 feature rows a fit
        # needs, so with it first the raw_* columns were NaN in both frames and the
        # comparison could not see a leak (a 3-row lookahead in the replay passed).
        cfg = _config(ensemble_seeds=(42, 7), ensemble_window_days=(200, 150))
        base = pit.build_pit_hmm_ensemble_series(spy, macro, cells=CELLS, config=cfg, cache=False,
                                                 start=start, end=end)
        spy2 = spy.copy()
        after = spy2.index > t
        spy2[after] = spy2[after] * np.linspace(0.5, 1.7, after.sum())
        vix2 = macro["VIXCLS"].copy()
        vix2[vix2.index > t] = 80.0
        mutated = pit.build_pit_hmm_ensemble_series(spy2, {"VIXCLS": vix2, "T10Y2Y": macro["T10Y2Y"]}, cells=CELLS,
                                                    config=cfg, cache=False, start=start, end=end)
        pd.testing.assert_frame_equal(base.loc[:t], mutated.loc[:t], check_exact=True)
        # The mutation was real: the readings after t (inside the walk) changed,
        # and the raw columns being compared are real readings, not NaN.
        assert len(base.loc[base.index > t]) == 5
        assert base.loc[:t, "raw_risk_on"].notna().all()
        assert not base.loc[base.index > t, "raw_risk_on"].equals(mutated.loc[mutated.index > t, "raw_risk_on"])
