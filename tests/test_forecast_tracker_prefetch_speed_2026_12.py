"""
tests/test_forecast_tracker_prefetch_speed_2026_12.py
=====================================================
The forecast-ledger prefetch (``naive_gate_stats_many``,
``mc_band_calibration_many``, ``get_skill_weights_many`` and the shared
``skill_model_stats_from_rows``) was made faster by parsing days once per
frame instead of once per symbol / model / row
(``docs/known_issues/forecast_ledger_prefetch_slow_2026_12.md``).

The contract is bit-identical output, so this module keeps the PRE-CHANGE
per-symbol implementations as a private oracle (``_old_*``) and asserts exact
equality (``repr`` of the whole result: values, NaN positions, key order) on a
seeded synthetic ledger in a temp SQLite store, plus the fallback shapes the
fast path declines (non-ISO day text) and a lookahead perturbation check.
"""

from __future__ import annotations

import math
import random
import sqlite3
import statistics
from datetime import datetime, timedelta, timezone
from typing import Dict, List

import numpy as np
import pandas as pd
import pytest

import forecasting.forecast_tracker as ft
from forecasting.forecast_tracker import (
    MODEL_NAIVE,
    ForecastTracker,
    compute_skill_vs_naive,
    compute_skill_weights_from_stats,
    count_non_overlapping_outcomes,
    effective_lookback_days,
    eastern_trading_day,
)

AS_OF = datetime(2026, 9, 21, 15, 0, tzinfo=timezone.utc)  # a Monday
HORIZONS = [10, 30, 60, 90]
MODELS = ["arima", "holt_winters", "monte_carlo", "naive", "cnn_lstm", "blend", "gated_blend"]


# ── Oracle: the per-symbol code as it was before the change ──────────────────

def _old_skill_model_stats_from_rows(df, horizon_days):
    if df is None or df.empty:
        return {}
    df = ft._latest_row_per_day(df)
    out = {}
    for (sym, name), grp in df.groupby(["symbol", "model_name"], sort=True):
        out.setdefault(str(sym), {})[str(name)] = (
            count_non_overlapping_outcomes(grp["day"], horizon_days),
            float(grp["squared_error"].astype(float).mean()),
        )
    return out


def _old_skill_weights(symbol, rows, horizon_days, min_obs):
    sym = str(symbol).upper()
    rows = [r for r in rows if r[1] == sym]
    if not rows:
        return {}
    df = pd.DataFrame(
        rows, columns=["id", "symbol", "model_name", "forecast_ts", "forecast_day", "squared_error"]
    )
    model_stats = _old_skill_model_stats_from_rows(df, horizon_days).get(sym, {})
    if not model_stats:
        return {}
    return compute_skill_weights_from_stats(model_stats, min_obs)


def _old_gate(rows, failed, syms, horizons, since_by_h, cutoff, min_price):
    def _blank(reason):
        return {"by_horizon": {h: {} for h in horizons}, "reason": reason}

    by_sym: Dict[str, list] = {}
    for r in rows:
        by_sym.setdefault(r[1], []).append(r)
    out = {}
    for s_ in syms:
        if s_ in failed:
            out[s_] = _blank("error")
            continue
        result = _blank(None)
        try:
            srows = by_sym.get(s_)
            if not srows:
                result["reason"] = "no completed forecasts in window"
                out[s_] = result
                continue
            df = pd.DataFrame(
                srows,
                columns=["id", "symbol", "model_name", "horizon_days", "forecast_ts",
                         "forecast_day", "forecast_price", "actual_price"],
            )
            df = ft._latest_row_per_day(df)
            by_h = result["by_horizon"]
            for h in horizons:
                sub = df[(df["horizon_days"] == h) & (df["_ts"] >= since_by_h[h])]
                if sub.empty:
                    continue
                due = pd.to_datetime(sub["day"], errors="coerce") + pd.offsets.BDay(h)
                sub = sub[due < cutoff]
                if sub.empty:
                    continue
                by_h[h] = compute_skill_vs_naive(
                    ft._pairs_with_naive(sub, with_day=True), min_price=min_price, horizon_days=h,
                )
            out[s_] = result
        except Exception:
            out[s_] = _blank("error")
    return out


def _old_band(rows, failed, hz_by, cutoff, window, min_rows, min_indep, max_scale, nominal, as_of=None):
    def _blank(reason):
        return {"scale": 1.0, "n": 0, "n_eff": 0, "reason": reason}

    def _fresh(s_, reason, per_h="no rows"):
        return {"by_horizon": {h: _blank(per_h) for h in hz_by[s_]}, "reason": reason}

    by_sym: Dict[str, list] = {}
    for r in rows:
        by_sym.setdefault(r[0], []).append(r[1:])
    out = {}
    for s_ in hz_by:
        horizons = hz_by[s_]
        if not horizons:
            out[s_] = _fresh(s_, "no as_of day")
            continue
        if s_ in failed:
            out[s_] = _fresh(s_, "error", "error")
            continue
        result = _fresh(s_, None)
        try:
            srows = by_sym.get(s_, [])
            by_h = result["by_horizon"]
            for h in horizons:
                matured = []
                days = []
                since_h = (pd.Timestamp(as_of) - pd.Timedelta(days=ft.band_calibration_lookback_days(
                    window, h, min_rows, min_indep))).isoformat()
                for hz, day, actual, lo, hi, scale, fts in srows:
                    if int(hz) != h or str(fts) < since_h:
                        continue
                    try:
                        due = pd.Timestamp(day) + pd.offsets.BDay(h)
                    except (TypeError, ValueError):
                        continue
                    if not due < cutoff:
                        continue
                    matured.append((actual, lo, hi, scale))
                    days.append(day)
                n = len(matured)
                n_eff = count_non_overlapping_outcomes(days, h) if days else 0
                if n < int(min_rows) or n_eff < int(min_indep):
                    by_h[h] = {"scale": 1.0, "n": n, "n_eff": n_eff,
                               "reason": f"insufficient_history (n={n}, n_eff={n_eff})"}
                    continue
                scale, used = ft.compute_band_scale(matured, nominal, max_scale)
                if scale is None or used < int(min_rows):
                    by_h[h] = {"scale": 1.0, "n": used, "n_eff": n_eff,
                               "reason": f"insufficient_usable_rows (n={used})"}
                    continue
                by_h[h] = {"scale": float(scale), "n": used, "n_eff": n_eff, "reason": None}
            out[s_] = result
        except Exception:
            out[s_] = _fresh(s_, "error", "error")
    return out


# ── Seeded synthetic ledger ──────────────────────────────────────────────────

_COLS = ("symbol, model_name, horizon_days, forecast_ts, forecast_price, actual_price, "
         "squared_error, forecast_lower, forecast_upper, recorded_at, forecast_day, "
         "origin_price, unscorable_reason, band_scale, actual_price_raw, squared_error_raw")


def _fe(sym, model, h, ts, fp, ap, day, lo=None, hi=None, unscorable=None, scale=None, origin=None):
    sq = None if ap is None or unscorable else (ap - fp) ** 2
    return (sym, model, h, ts, fp, ap, sq, lo, hi, ts, day, origin if origin is not None else fp,
            unscorable, scale, ap, sq)


def _build_rows(seed=7, *, odd_day_text=False) -> List[tuple]:
    rng = random.Random(seed)
    rows = []
    base = datetime(2026, 4, 1, 14, 30, tzinfo=timezone.utc)
    symbols = ["A01", "A02", "A03", "A04", "A05", "A06"]
    for sym in symbols + ["SUBD", "NONAIVE", "THIN"]:
        price0 = 0.5 if sym == "SUBD" else rng.uniform(20, 300)
        ndays = 6 if sym == "THIN" else 150
        for d in range(ndays):
            # weekends included on purpose: BDay from Sat/Sun
            ts_dt = base + timedelta(days=d, minutes=rng.randint(0, 400))
            ts = ts_dt.isoformat()
            day = ts[:10]
            p = price0 * math.exp(rng.gauss(0, 0.05))
            for h in HORIZONS:
                actual_ok = rng.random() < 0.92
                for m in MODELS:
                    if sym == "NONAIVE" and m == "naive":
                        continue
                    fp = p if m == "naive" else p * math.exp(rng.gauss(0, 0.04))
                    if m != "naive" and rng.random() < 0.05:
                        fp = p  # exact tie with naive's price
                    ap = None
                    if actual_ok:
                        shared = p * math.exp(rng.gauss(0, 0.06))
                        ap = shared if rng.random() < 0.05 else shared * math.exp(rng.gauss(0, 0.001))
                        if m != "naive" and fp == p and rng.random() < 0.5:
                            ap = p  # actual equals the naive price: direction sign 0
                    lo = hi = scale = None
                    if m == "monte_carlo":
                        lo, hi = p * 0.9, p * 1.12
                        scale = rng.choice([None, 1.0, 1.3])
                    unscorable = "sub_dollar_origin" if (sym == "SUBD" and ap is not None) else None
                    fday = None if rng.random() < 0.08 else day  # legacy NULL forecast_day
                    if odd_day_text and sym == "A02" and d % 9 == 0:
                        fday = f"{day[:4]}/{day[5:7]}/{day[8:]}"
                    rows.append(_fe(sym, m, h, ts, fp, ap, fday, lo, hi, unscorable, scale))
                    # same-day duplicate, later timestamp (the collapse keeps the last)
                    if rng.random() < 0.06:
                        ts2 = (ts_dt + timedelta(hours=2)).isoformat()
                        rows.append(_fe(sym, m, h, ts2, fp * 1.01, None if ap is None else ap * 1.002,
                                        fday, lo, hi, unscorable, scale))
    return rows


def _make_tracker(tmp_path, rows) -> ForecastTracker:
    path = str(tmp_path / "ledger.db")
    tracker = ForecastTracker(db_path=path)
    conn = sqlite3.connect(path)
    conn.executemany(
        f"INSERT INTO forecast_errors ({_COLS}) VALUES ({','.join('?' * 16)})", rows
    )
    conn.commit()
    conn.close()
    return tracker


SYMS = ["A01", "A02", "A03", "A04", "A05", "A06", "SUBD", "NONAIVE", "THIN", "EMPTY"]


def _spy_rows(tracker):
    """Record what ``_bulk_rows`` returns so the oracle post-processes the very rows the new
    code read."""
    seen = {}
    real = tracker._bulk_rows

    def spy(symbols, query, log_failure):
        rows, failed = real(symbols, query, log_failure)
        seen["rows"], seen["failed"] = rows, failed
        return rows, failed

    tracker._bulk_rows = spy
    return seen


@pytest.fixture(scope="module")
def golden_rows():
    return _build_rows()


def _same(a, b):
    assert repr(a) == repr(b)
    assert a == b


def _gate_oracle_inputs(horizons, window_days, min_obs):
    as_of_ts = pd.Timestamp(AS_OF)
    cutoff = pd.Timestamp(eastern_trading_day(as_of_ts))
    since_by_h = {h: as_of_ts - pd.Timedelta(days=effective_lookback_days(window_days, h, min_obs))
                  for h in horizons}
    return cutoff, since_by_h


# ── Golden equivalence ───────────────────────────────────────────────────────

class TestGateEquivalence:
    @pytest.mark.parametrize("min_obs,min_price", [(5, 1.0), (30, 1.0), (3, 0.25)])
    def test_matches_old_per_symbol_path(self, tmp_path, golden_rows, min_obs, min_price):
        tracker = _make_tracker(tmp_path, golden_rows)
        seen = _spy_rows(tracker)
        new = tracker.naive_gate_stats_many(SYMS, HORIZONS, 365, AS_OF, min_price=min_price, min_obs=min_obs)
        cutoff, since_by_h = _gate_oracle_inputs(HORIZONS, 365, min_obs)
        old = _old_gate(seen["rows"], seen["failed"], SYMS, HORIZONS, since_by_h, cutoff, min_price)
        _same(new, old)
        # not a vacuous comparison
        assert new["A01"]["by_horizon"][10] and new["A01"]["by_horizon"][10]["blend"]["n"] > 20
        assert new["EMPTY"]["reason"] == "no completed forecasts in window"
        assert new["NONAIVE"]["by_horizon"][10] == {}
        if min_price >= 1.0:
            assert new["SUBD"]["by_horizon"][10] == {}  # sub-$1 pairs all dropped

    def test_fast_path_is_taken_and_fallback_equals_it(self, tmp_path, golden_rows, monkeypatch):
        tracker = _make_tracker(tmp_path, golden_rows)
        taken = []
        real = ft._naive_gate_bulk

        def wrapped(*a, **k):
            r = real(*a, **k)
            taken.append(r is not None)
            return r

        monkeypatch.setattr(ft, "_naive_gate_bulk", wrapped)
        fast = tracker.naive_gate_stats_many(SYMS, HORIZONS, 365, AS_OF, min_obs=5)
        assert taken == [True]
        monkeypatch.setattr(ft, "_naive_gate_bulk", lambda *a, **k: None)
        slow = tracker.naive_gate_stats_many(SYMS, HORIZONS, 365, AS_OF, min_obs=5)
        _same(fast, slow)

    def test_non_iso_day_text_falls_back_and_still_matches(self, tmp_path):
        rows = _build_rows(seed=11, odd_day_text=True)
        tracker = _make_tracker(tmp_path, rows)
        seen = _spy_rows(tracker)
        new = tracker.naive_gate_stats_many(SYMS, HORIZONS, 365, AS_OF, min_obs=5)
        cutoff, since_by_h = _gate_oracle_inputs(HORIZONS, 365, 5)
        old = _old_gate(seen["rows"], seen["failed"], SYMS, HORIZONS, since_by_h, cutoff, 1.0)
        _same(new, old)

    def test_lookahead_perturbation(self, tmp_path, golden_rows):
        """Rows past ``as_of`` and rows not yet matured at the cutoff must not move any result."""
        base = _make_tracker(tmp_path, golden_rows)
        ref = base.naive_gate_stats_many(SYMS, HORIZONS, 365, AS_OF, min_obs=5)
        cutoff = pd.Timestamp(eastern_trading_day(pd.Timestamp(AS_OF)))
        mutated = []
        for r in golden_rows:
            r = list(r)
            ts = pd.Timestamp(r[3])
            day = r[10] or r[3][:10]
            due = pd.Timestamp(str(day).replace("/", "-")) + pd.offsets.BDay(r[2])
            if ts > pd.Timestamp(AS_OF) or not due < cutoff:
                if r[5] is not None:
                    r[4] *= 7.0
                    r[5] *= 0.1
                    r[7] = r[8] = None
            mutated.append(tuple(r))
        sub = tmp_path / "mut"
        sub.mkdir()
        got = _make_tracker(sub, mutated).naive_gate_stats_many(SYMS, HORIZONS, 365, AS_OF, min_obs=5)
        _same(ref, got)


class TestBandEquivalence:
    @pytest.mark.parametrize("min_rows,min_indep", [(1, 1), (20, 3), (40, 8)])
    def test_matches_old_per_symbol_path(self, tmp_path, golden_rows, min_rows, min_indep):
        tracker = _make_tracker(tmp_path, golden_rows)
        seen = _spy_rows(tracker)
        hz_by = {s: HORIZONS for s in SYMS}
        hz_by["A02"] = [10, 90]
        hz_by["A03"] = []
        kw = dict(window_days=400, min_rows=min_rows, min_independent=min_indep)
        new = tracker.mc_band_calibration_many(hz_by, AS_OF, **kw)
        cutoff = pd.Timestamp(eastern_trading_day(pd.Timestamp(AS_OF)))
        old = _old_band(seen["rows"], seen["failed"], {k.upper(): v for k, v in hz_by.items()},
                        cutoff, 400, min_rows, min_indep, ft.MC_BAND_CALIBRATION_MAX_SCALE,
                        ft.MC_NOMINAL_COVERAGE, as_of=AS_OF)
        _same(new, old)
        if min_rows == 20:
            assert any(v["reason"] is None for v in new["A01"]["by_horizon"].values())

    def test_non_iso_day_text_matches(self, tmp_path):
        tracker = _make_tracker(tmp_path, _build_rows(seed=11, odd_day_text=True))
        seen = _spy_rows(tracker)
        hz_by = {s: HORIZONS for s in SYMS}
        new = tracker.mc_band_calibration_many(hz_by, AS_OF, window_days=400, min_rows=5, min_independent=2)
        cutoff = pd.Timestamp(eastern_trading_day(pd.Timestamp(AS_OF)))
        old = _old_band(seen["rows"], seen["failed"], hz_by, cutoff, 400, 5, 2,
                        ft.MC_BAND_CALIBRATION_MAX_SCALE, ft.MC_NOMINAL_COVERAGE, as_of=AS_OF)
        _same(new, old)


class TestSkillWeightsEquivalence:
    @pytest.mark.parametrize("h", HORIZONS)
    @pytest.mark.parametrize("min_obs", [3, 30])
    def test_matches_old_per_symbol_path(self, tmp_path, golden_rows, h, min_obs):
        tracker = _make_tracker(tmp_path, golden_rows)
        seen = _spy_rows(tracker)
        new = tracker.get_skill_weights_many(SYMS, h, 60, min_obs, as_of=AS_OF)
        old = {}
        for s_ in SYMS:
            if s_ in seen["failed"]:
                old[s_] = {}
                continue
            by = [r for r in seen["rows"] if r[1] == s_]
            old[s_] = _old_skill_weights(s_, by, h, min_obs)
        _same(new, old)
        if h == 10 and min_obs == 3:
            assert new["A01"], "fixture must exercise real weights"

    @pytest.mark.parametrize("h", [10, 30])
    def test_stats_from_rows_with_nan_and_odd_days(self, h):
        rng = random.Random(3)
        recs = []
        for i in range(600):
            sym = rng.choice(["X", "Y", "Z"])
            model = rng.choice(["arima", "naive", "blend"])
            ts = datetime(2026, 6, 1, 15, tzinfo=timezone.utc) + timedelta(days=rng.randint(0, 120),
                                                                           hours=rng.randint(0, 8))
            fday = None if rng.random() < 0.1 else ts.date().isoformat()
            se = float("nan") if rng.random() < 0.05 else rng.random() * 3
            recs.append((i + 1, sym, model, ts.isoformat(), fday, se))
        df = pd.DataFrame(recs, columns=["id", "symbol", "model_name", "forecast_ts", "forecast_day",
                                         "squared_error"])
        _same(ft.skill_model_stats_from_rows(df, h), _old_skill_model_stats_from_rows(df, h))
        assert ft._skill_model_stats_fast(ft._latest_row_per_day(df), h) is not None
        odd = df.copy()
        odd.loc[odd.index[::7], "forecast_day"] = "06/01/2026"
        _same(ft.skill_model_stats_from_rows(odd, h), _old_skill_model_stats_from_rows(odd, h))


# ── Building blocks ──────────────────────────────────────────────────────────

class TestBuildingBlocks:
    @pytest.mark.parametrize("seed", range(6))
    def test_count_non_overlapping_codes_matches_pandas_version(self, seed):
        rng = random.Random(seed)
        start = datetime(2026, 1, 1)
        for _ in range(40):
            days = [(start + timedelta(days=rng.randint(0, 300))).date().isoformat()
                    for _ in range(rng.randint(0, 120))]
            cal = ft._build_day_calendar(days) if days else None
            for h in (0, 1, 2, 3, 5, 10, 30, 60, 90):
                expect = count_non_overlapping_outcomes(days, h)
                got = 0 if cal is None else ft._count_non_overlapping_codes(cal.codes(days), cal, h)
                assert got == expect, (seed, h)

    def test_due_dates_match_bday_for_every_weekday(self):
        days = [(datetime(2026, 3, 2) + timedelta(days=i)).date().isoformat() for i in range(14)]
        cal = ft._build_day_calendar(days)
        for h in range(1, 40):
            expect = (pd.DatetimeIndex(pd.to_datetime(days)) + pd.offsets.BDay(h)).as_unit("ns").asi8
            assert np.array_equal(cal.due_ns(h), expect)

    def test_calendar_declines_non_iso_or_invalid(self):
        assert ft._build_day_calendar(["2026-01-01", "01/02/2026"]) is None
        assert ft._build_day_calendar(["2026-13-45"]) is None
        assert ft._build_day_calendar([]) is None

    @pytest.mark.parametrize("seed", range(5))
    def test_skill_stats_from_columns_matches_pair_loop(self, seed):
        rng = np.random.default_rng(seed)
        n = 400
        names = rng.choice(["m1", "m2", "m3", "naive"], size=n).astype(object)
        f = rng.uniform(0.2, 120, n)
        a = rng.uniform(0.2, 120, n)
        p0 = rng.uniform(0.2, 120, n)
        a0 = rng.uniform(0.2, 120, n)
        tie = rng.random(n) < 0.1
        f[tie] = p0[tie]
        a[tie] = p0[tie]
        em_tie = rng.random(n) < 0.1
        a0[em_tie] = p0[em_tie]
        f[rng.random(n) < 0.03] = np.nan
        a[rng.random(n) < 0.03] = -1.0
        a0[rng.random(n) < 0.03] = 0.0
        days = [(datetime(2026, 2, 1) + timedelta(days=int(i))).date().isoformat()
                for i in rng.integers(0, 150, n)]
        cal = ft._build_day_calendar(days)
        codes = cal.codes(days)
        for h in (10, 30):
            got = ft._skill_stats_from_columns(names, f, a, p0, a0, codes, cal, 1.0, h)
            pairs = list(zip(names, f, a, p0, a0, days, strict=True))
            _same(got, compute_skill_vs_naive(pairs, min_price=1.0, horizon_days=h))

    def test_skill_stats_from_columns_declines_degenerate_ratio(self):
        cal = ft._build_day_calendar(["2026-02-02"])
        with pytest.raises(ft._FastPathUnavailable):
            ft._skill_stats_from_columns(
                np.array(["m"], dtype=object), np.array([1e308]), np.array([1e-300]),
                np.array([5.0]), np.array([5.0]), np.array([0]), cal, 1.0, 10)


# ── Per-symbol rescue (batch review 22, br007) ───────────────────────────────
# One degenerate price ratio on one symbol used to make ``_naive_gate_bulk`` give
# up for EVERY symbol (~25 s per cycle on the live 260). The bulk path now hands
# only the offending symbols to the old per-symbol code. The observable for "the
# old per-symbol path ran for S" is ``_pairs_with_naive``: only that path calls
# it (the bulk path builds its own columns), and it receives S's own frame, so
# these assertions mean the same thing before and after the change.

_OVERFLOW = (1e308, 1e-300)    # forecast/actual overflows to inf  -> old code: inf median
_UNDERFLOW = (1e-300, 1e308)   # forecast/actual underflows to 0.0 -> old code: ValueError -> error shape
_BASE_DAY = datetime(2026, 4, 1, tzinfo=timezone.utc).date()


def _degenerate_rows(rows, sym, horizon, day_offsets, ratio):
    """``rows`` with the completed ``blend`` rows of ``sym`` at ``horizon`` on the given day offsets
    (from 2026-04-01) given a price pair whose ratio is not a finite positive float."""
    fp, ap = ratio
    wanted = {(_BASE_DAY + timedelta(days=d)).isoformat() for d in day_offsets}
    out, hit = [], 0
    for r in rows:
        if (r[0] == sym and r[1] == "blend" and r[2] == horizon and r[5] is not None
                and r[12] is None and r[3][:10] in wanted):
            r = list(r)
            r[4], r[5], r[14] = fp, ap, ap
            r = tuple(r)
            hit += 1
        out.append(r)
    assert hit, "fixture must actually inject degenerate rows"
    return out


def _error_shape():
    return {"by_horizon": {h: {} for h in HORIZONS}, "reason": "error"}


@pytest.fixture(scope="module")
def reference(golden_rows, tmp_path_factory):
    """The unmutated ledger's result: what every NON-offending symbol must still get."""
    tracker = _make_tracker(tmp_path_factory.mktemp("ref"), golden_rows)
    return tracker.naive_gate_stats_many(SYMS, HORIZONS, 365, AS_OF, min_obs=5)


class TestPerSymbolFallback:
    @staticmethod
    def _run(tmp_path, rows, monkeypatch, *, boom_for=None):
        """Return ``(new, oracle, slow_symbols)`` for ``rows``; ``slow_symbols`` are the symbols the
        old per-symbol path ran for."""
        tracker = _make_tracker(tmp_path, rows)
        seen = _spy_rows(tracker)
        called: List[str] = []
        real = ft._pairs_with_naive

        def spy(sub, *a, **k):
            syms = sorted(sub["symbol"].unique())
            called.extend(syms)
            if boom_for is not None and boom_for in syms:
                raise RuntimeError("injected failure")
            return real(sub, *a, **k)

        monkeypatch.setattr(ft, "_pairs_with_naive", spy)
        new = tracker.naive_gate_stats_many(SYMS, HORIZONS, 365, AS_OF, min_obs=5)
        monkeypatch.setattr(ft, "_pairs_with_naive", real)
        cutoff, since_by_h = _gate_oracle_inputs(HORIZONS, 365, 5)
        old = _old_gate(seen["rows"], seen["failed"], SYMS, HORIZONS, since_by_h, cutoff, 1.0)
        return new, old, sorted(set(called))

    def test_clean_ledger_runs_no_per_symbol_path(self, tmp_path, golden_rows, monkeypatch):
        new, old, slow = self._run(tmp_path, golden_rows, monkeypatch)
        _same(new, old)
        assert slow == []

    def test_overflow_ratio_rescues_only_that_symbol(self, tmp_path, golden_rows, monkeypatch, reference):
        rows = _degenerate_rows(golden_rows, "A03", 10, range(100, 110), _OVERFLOW)
        new, old, slow = self._run(tmp_path, rows, monkeypatch)
        _same(new, old)
        assert slow == ["A03"]
        # The old code scores an overflowing ratio as an inf per-row log error (a loss), not as an
        # error shape; the median over ~100 pairs barely moves. Not a vacuous case: the injected rows
        # were scored (more losses than on the clean ledger), not dropped.
        assert new["A03"]["reason"] is None
        blend, clean = new["A03"]["by_horizon"][10]["blend"], reference["A03"]["by_horizon"][10]["blend"]
        assert blend["losses"] > clean["losses"]
        assert blend["n"] == clean["n"]
        for s_ in SYMS:
            if s_ != "A03":
                assert repr(new[s_]) == repr(reference[s_]), s_

    def test_underflow_ratio_is_the_error_shape_for_all_horizons(self, tmp_path, golden_rows, monkeypatch, reference):
        rows = _degenerate_rows(golden_rows, "A03", 10, range(100, 110), _UNDERFLOW)
        new, old, slow = self._run(tmp_path, rows, monkeypatch)
        _same(new, old)
        assert slow == ["A03"]
        # math.log(0.0) raises in the old code: the WHOLE symbol is the error shape, horizons that
        # scored fine included (the rescue must not keep a partial bulk result)
        assert new["A03"] == _error_shape()
        assert reference["A03"]["by_horizon"][30], "the other horizons did score before"
        for s_ in SYMS:
            if s_ != "A03":
                assert repr(new[s_]) == repr(reference[s_]), s_

    def test_two_offenders_rescued_and_nobody_else(self, tmp_path, golden_rows, monkeypatch, reference):
        rows = _degenerate_rows(golden_rows, "A02", 30, range(90, 100), _OVERFLOW)
        rows = _degenerate_rows(rows, "A05", 10, range(100, 110), _UNDERFLOW)
        new, old, slow = self._run(tmp_path, rows, monkeypatch)
        _same(new, old)
        assert slow == ["A02", "A05"]
        assert new["A05"] == _error_shape()
        for s_ in SYMS:
            if s_ not in ("A02", "A05"):
                assert repr(new[s_]) == repr(reference[s_]), s_

    def test_offender_at_a_late_horizon_leaves_no_stale_partial_result(self, tmp_path, golden_rows, monkeypatch,
                                                                       reference):
        # h=10/30/60 of A03 are scored by the bulk path before h=90 declines; the rescue must replace them
        rows = _degenerate_rows(golden_rows, "A03", 90, range(0, 12), _UNDERFLOW)
        new, old, slow = self._run(tmp_path, rows, monkeypatch)
        _same(new, old)
        assert slow == ["A03"]
        assert new["A03"] == _error_shape()

    def test_a_failing_rescue_is_that_symbols_error_shape_only(self, tmp_path, golden_rows, monkeypatch, reference):
        rows = _degenerate_rows(golden_rows, "A03", 10, range(100, 110), _OVERFLOW)
        new, _old, slow = self._run(tmp_path, rows, monkeypatch, boom_for="A03")
        assert slow == ["A03"]
        assert new["A03"] == _error_shape()
        for s_ in SYMS:
            if s_ != "A03":
                assert repr(new[s_]) == repr(reference[s_]), s_

    @pytest.mark.parametrize("h", [10, 30])
    def test_skill_weights_have_no_degenerate_value_cliff(self, h):
        """The skill-weight stats do no ratio math: inf / NaN squared errors on one symbol neither raise nor
        make the whole frame decline to the slow loop (pins the br007 audit: only the gate had that cliff)."""
        rng = random.Random(5)
        recs = []
        for i in range(500):
            sym = rng.choice(["X", "Y", "Z"])
            model = rng.choice(["arima", "naive", "blend"])
            ts = datetime(2026, 6, 1, 15, tzinfo=timezone.utc) + timedelta(days=rng.randint(0, 100))
            se = rng.random() * 3
            if sym == "Y" and rng.random() < 0.2:
                se = float("inf") if rng.random() < 0.5 else float("nan")
            recs.append((i + 1, sym, model, ts.isoformat(), ts.date().isoformat(), se))
        df = pd.DataFrame(recs, columns=["id", "symbol", "model_name", "forecast_ts", "forecast_day",
                                         "squared_error"])
        _same(ft.skill_model_stats_from_rows(df, h), _old_skill_model_stats_from_rows(df, h))
        assert ft._skill_model_stats_fast(ft._latest_row_per_day(df), h) is not None
