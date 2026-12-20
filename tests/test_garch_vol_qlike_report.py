"""Tests for scripts/garch_vol_qlike_report.py (measurement-only QLIKE walk)."""
from __future__ import annotations

import math
import socket
from typing import Any, Dict, Optional

import numpy as np
import pandas as pd
import pytest

from scripts import garch_vol_qlike_report as g


def _closes(n: int, seed: int = 0, base: float = 100.0) -> pd.Series:
    rng = np.random.default_rng(seed)
    r = rng.normal(0.0003, 0.012, n)
    idx = pd.bdate_range("2020-01-01", periods=n)
    return pd.Series(base * np.exp(np.cumsum(r)), index=idx)


def _fake_fit(closes: pd.Series, horizons) -> Dict[str, Any]:
    """Deterministic stand-in for the GARCH fit: depends only on closes."""
    r = np.log(closes.to_numpy()[1:] / closes.to_numpy()[:-1])
    ann = float(np.std(r[-60:], ddof=1) * math.sqrt(252.0))
    return {"term_structure": {int(h): ann for h in horizons}, "nu": 6.0, "fitted": True}


class TestQlike:
    def test_zero_when_forecast_equals_rv(self):
        assert g.qlike(0.0004, 0.0004) == pytest.approx(0.0, abs=1e-15)

    @pytest.mark.parametrize("f", [0.0001, 0.0002, 0.0008, 0.01])
    def test_positive_otherwise(self, f):
        assert g.qlike(0.0004, f) > 0.0

    def test_invalid_is_nan(self):
        assert math.isnan(g.qlike(0.0, 0.1))
        assert math.isnan(g.qlike(0.1, float("nan")))
        assert math.isnan(g.qlike(0.1, -1.0))


class TestEwma:
    def test_matches_hand_calculation(self):
        r = [0.01, -0.02, 0.03]
        lam = 0.94
        s2 = (0.01 ** 2 + 0.02 ** 2 + 0.03 ** 2) / 3  # seed: mean square of the first <=20
        for x in r:
            s2 = lam * s2 + (1 - lam) * x * x
        assert g.ewma_var(r, lam) == pytest.approx(s2, rel=1e-12)
        # explicit expansion of the last step
        s_prev = lam * ((0.0001 + 0.0004 + 0.0009) / 3) + 0.06 * 0.0001
        s_prev = lam * s_prev + 0.06 * 0.0004
        assert g.ewma_var(r, lam) == pytest.approx(lam * s_prev + 0.06 * 0.0009, rel=1e-12)

    def test_empty_is_nan(self):
        assert math.isnan(g.ewma_var([]))


class TestGarchConversion:
    def test_h_day_variance_is_h_times_daily_sigma_squared(self):
        ts = {1: 0.2, 10: 0.3}
        assert g.garch_h_variance(ts, 1) == pytest.approx((0.2 / math.sqrt(252)) ** 2)
        assert g.garch_h_variance(ts, 10) == pytest.approx(10 * (0.3 / math.sqrt(252)) ** 2)
        assert math.isnan(g.garch_h_variance(ts, 5))
        assert math.isnan(g.garch_h_variance(None, 1))


class TestLookahead:
    def test_forecasts_ignore_future_closes(self):
        c = _closes(400)
        t = 300
        ts = {1: 0.2, 10: 0.25}
        base = g.forecasts_for_origin(c.to_numpy()[:t + 1], (1, 10), ts)
        mutated = c.copy()
        mutated.iloc[t + 1:] *= 7.0
        again = g.forecasts_for_origin(mutated.to_numpy()[:t + 1], (1, 10), ts)
        assert base == again  # bit-identical

    def test_walk_forecasts_before_perturbation_are_identical(self):
        c = _closes(420)
        kw = dict(horizons=(1, 5), refit_every=7, min_history=100, fit_fn=_fake_fit)
        a = g.walk_symbol(c, **kw)["records"]
        k = 350
        m = c.copy()
        m.iloc[k + 1:] *= 3.0
        b = g.walk_symbol(m, **kw)["records"]
        cut = c.index[k]
        fa = [(r["date"], r["h"], r["f_garch"], r["f_ewma"], r["f_std20"]) for r in a if r["date"] <= cut]
        fb = [(r["date"], r["h"], r["f_garch"], r["f_ewma"], r["f_std20"]) for r in b if r["date"] <= cut]
        assert fa and fa == fb


class TestDrops:
    def test_flat_prices_drop_rv_and_count(self):
        idx = pd.bdate_range("2020-01-01", periods=200)
        c = pd.Series(100.0, index=idx)
        res = g.walk_symbol(c, (1,), min_history=50, fit_fn=_fake_fit)
        assert res["records"] == []
        cnt = res["counts"][1]
        assert cnt["dropped_rv"] == cnt["origins"] > 0

    def test_fallback_fit_is_counted_and_excluded(self):
        def fallback(closes, horizons):
            return {"term_structure": {int(h): 0.2 for h in horizons}, "nu": None, "fitted": False}

        res = g.walk_symbol(_closes(200), (1,), min_history=50, fit_fn=fallback)
        assert res["records"] == []
        assert res["counts"][1]["garch_fallback"] > 0
        assert res["counts"][1]["scored"] == 0


class _FakeStore:
    def __init__(self, frames: Dict[str, pd.DataFrame]):
        self.frames = frames
        self.calls = []

    def coverage(self, variant, symbol):
        if symbol not in self.frames:
            return None
        from data.eod_bar_store import Coverage
        f = self.frames[symbol]
        return Coverage(variant=variant, symbol=symbol, checked_through=str(f.index[-1].date()))

    def read(self, symbol, variant, start, end, *, allow_fetch=False, **kw):
        assert allow_fetch is False
        self.calls.append(symbol)
        return self.frames[symbol]


class TestReader:
    def test_symbol_without_bars_is_unavailable_and_no_network(self, monkeypatch):
        def boom(*a, **k):
            raise AssertionError("network call")

        monkeypatch.setattr(socket.socket, "connect", boom)
        store = _FakeStore({})
        closes, un = g.read_closes(["NOPE"], store=store)
        assert closes == {}
        assert "no stored bars" in un["NOPE"]
        rep = g.build_report(["NOPE"], (1,), store=store, fit_fn=_fake_fit)
        assert rep["symbols_scored"] == [] and "NOPE" in rep["unavailable"]

    def test_missing_store_file_is_unavailable(self, tmp_path, monkeypatch):
        from data import eod_bar_store as ebs
        store = ebs.EodBarStore(db_path=tmp_path / "absent.db")
        monkeypatch.setattr(ebs, "get_store", lambda: store)
        monkeypatch.setattr(ebs, "store_enabled", lambda: True)
        closes, un = g.read_closes(["SPY"])
        assert closes == {} and "bar store unavailable" in un["SPY"]
        assert not (tmp_path / "absent.db").exists()  # reading never creates the store


class TestEndToEnd:
    def test_tiny_run(self):
        frames = {}
        for i, s in enumerate(("AAA", "BBB")):
            c = _closes(260, seed=i + 1)
            frames[s] = pd.DataFrame({"Close": c})
        store = _FakeStore(frames)
        rep = g.build_report(["AAA", "BBB", "ZZZ"], (1, 5), store=store, refit_every=5,
                             min_history=100, fit_fn=_fake_fit)
        assert rep["symbols_scored"] == ["AAA", "BBB"]
        assert "ZZZ" in rep["unavailable"]
        for h in ("1", "5"):
            b = rep["results"][h]
            assert b["n_origins"] > 100
            for m in g.MODELS:
                assert b["mean_qlike"][m] > 0.0
            t = b["tests"]["garch_vs_ewma"]
            assert t["n_dates"] > 100 and "DM-type" in t["method"]
        assert "DM-type" in g.render_text(rep)

    def test_real_garch_few_fits(self):
        pytest.importorskip("arch")
        frames = {"AAA": pd.DataFrame({"Close": _closes(140, seed=3)})}
        rep = g.build_report(["AAA"], (1,), store=_FakeStore(frames), refit_every=40, min_history=100)
        b = rep["results"]["1"]
        assert b["counts"]["origins"] > 0
        assert b["n_origins"] + b["counts"]["garch_fallback"] + b["counts"]["garch_unavailable"] \
            + b["counts"]["dropped_nonfinite"] + b["counts"]["dropped_rv"] == b["counts"]["origins"]
