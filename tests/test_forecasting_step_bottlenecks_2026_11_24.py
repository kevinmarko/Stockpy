"""
tests/test_forecasting_step_bottlenecks_2026_11_24.py
=====================================================
ForecastingStep bottleneck work (2026-11-24):

* ``ForecastTracker.batch()`` -- one ledger commit per symbol for its
  ``update_actuals`` + per-horizon ``record_forecasts``; identical rows,
  savepoint-scoped failures, whole-batch rollback when the block raises, and
  no interleaving of another thread's statements on the shared connection.
* ``update_actuals(cycle_bars=...)`` -- the cycle's own bars stand in for
  the tracker's ``HistoricalStore`` read only when they cover the same
  window and are not a substituted (other-vendor) frame; results equal the
  store path.
* Per-phase timers on ``ForecastingEngine`` and the one INFO line
  ``ForecastingStep`` logs per cycle; timers never change a result.
"""
from __future__ import annotations

import math
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

import forecasting_engine
from forecasting.forecast_tracker import ForecastTracker
from forecasting_engine import ForecastingEngine
from settings import settings


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

class _CountingConn:
    """sqlite3.Connection proxy that counts ``commit()`` calls (a real
    Connection's attributes are read-only, so it cannot be patched)."""

    def __init__(self, real: sqlite3.Connection) -> None:
        self._real = real
        self.commits = 0

    def commit(self):
        self.commits += 1
        return self._real.commit()

    def __getattr__(self, name):
        return getattr(self._real, name)


def _tracker(tmp_path, name="ledger.db") -> ForecastTracker:
    return ForecastTracker(db_path=str(tmp_path / name))


def _counting(tracker: ForecastTracker) -> _CountingConn:
    conn = _CountingConn(tracker._new_connection())
    tracker._conn = conn
    return conn


def _rows(tracker: ForecastTracker, drop=("recorded_at",)):
    conn = sqlite3.connect(tracker._db_path)
    try:
        cur = conn.execute("SELECT * FROM forecast_errors ORDER BY id")
        cols = [d[0] for d in cur.description]
        keep = [i for i, c in enumerate(cols) if c not in drop]
        return [tuple(r[i] for i in keep) for r in cur.fetchall()]
    finally:
        conn.close()


def _bars(days_back: int = 700, end_offset_days: int = 1) -> pd.DataFrame:
    end = pd.Timestamp.now().normalize() - pd.Timedelta(days=end_offset_days)
    idx = pd.bdate_range(end - pd.Timedelta(days=days_back), end)
    # A function of the DATE (not the position), so frames of different
    # lengths agree on every day they share -- like the store and the cycle.
    close = 100.0 + (idx - pd.Timestamp("2020-01-01")).days.to_numpy() * 0.01
    return pd.DataFrame(
        {"Open": close, "High": close, "Low": close, "Close": close, "Volume": 1e6},
        index=idx,
    )


def _cycle(days_back: int = 700) -> pd.DataFrame:
    """A cycle frame as data_engine's store path hands it over (tagged)."""
    from forecasting.forecast_tracker import CYCLE_BARS_FROM_STORE_ATTR
    df = _bars(days_back)
    df.attrs[CYCLE_BARS_FROM_STORE_ATTR] = True
    return df


_PAST_TS = datetime.now(timezone.utc) - timedelta(days=60)
_NOW = datetime.now(timezone.utc)


def _seed_pending(tracker: ForecastTracker, symbol: str = "AAA") -> None:
    """Rows due ~40 business days ago (10d horizon, recorded 60 days ago)."""
    tracker.record_forecasts(symbol, 10, {"arima": 101.0, "naive": 100.0}, _PAST_TS)


def _symbol_writes(tracker: ForecastTracker, symbol: str, bars) -> None:
    """One symbol's ledger writes, the way generate_forecast makes them."""
    tracker.update_actuals(symbol, [10, 30, 60, 90], 120.0, _NOW, bars=bars)
    for h in (10, 30, 60, 90):
        tracker.record_forecasts(
            symbol, h, {"arima": 120.0 + h, "monte_carlo": 121.0 + h, "naive": 120.0}, _NOW,
            model_bounds={"monte_carlo": (110.0, 130.0)},
        )


class _Unbindable:
    """Passes record_forecasts' ``price > 0`` filter, then fails to bind."""

    def __gt__(self, other):
        return True

    def __bool__(self):
        return True


# ---------------------------------------------------------------------------
# batch()
# ---------------------------------------------------------------------------

class TestBatchCommits:
    def test_identical_rows_and_one_commit(self, tmp_path):
        bars = _bars()
        plain = _tracker(tmp_path, "plain.db")
        batched = _tracker(tmp_path, "batched.db")
        _seed_pending(plain)
        _seed_pending(batched)

        plain_conn = _counting(plain)
        _symbol_writes(plain, "AAA", bars)

        batched_conn = _counting(batched)
        batched.pop_timings()  # drop the seeding commit
        with batched.batch():
            _symbol_writes(batched, "AAA", bars)

        assert _rows(plain) == _rows(batched)
        # The seeded rows really were scored (the batch covers update_actuals).
        scored = sqlite3.connect(batched._db_path).execute(
            "SELECT COUNT(*) FROM forecast_errors WHERE actual_price IS NOT NULL"
        ).fetchone()[0]
        assert scored == 2
        assert plain_conn.commits == 5  # 1 update_actuals + 4 record_forecasts
        assert batched_conn.commits == 1
        assert batched.pop_timings()["commits"] == 1

    def test_reads_inside_batch_see_its_own_writes(self, tmp_path):
        t = _tracker(tmp_path)
        with t.batch():
            t.record_forecasts("AAA", 10, {"arima": 101.0}, _NOW)
            assert t.pending_count("AAA", 10) == 1
        assert t.pending_count("AAA", 10) == 1

    def test_exception_in_block_rolls_back_everything_and_releases_lock(self, tmp_path):
        t = _tracker(tmp_path)
        with pytest.raises(RuntimeError):
            with t.batch():
                t.record_forecasts("AAA", 10, {"arima": 101.0}, _NOW)
                t.record_forecasts("AAA", 30, {"arima": 102.0}, _NOW)
                raise RuntimeError("boom")
        assert _rows(t) == []
        # Lock released: another thread can write and commit.
        done = threading.Event()

        def _other():
            t.record_forecasts("BBB", 10, {"arima": 50.0}, _NOW)
            done.set()

        th = threading.Thread(target=_other)
        th.start()
        th.join(5)
        assert done.is_set()
        assert len(_rows(t)) == 1

    def test_failing_call_only_undoes_itself(self, tmp_path):
        t = _tracker(tmp_path)
        conn = _counting(t)
        with t.batch():
            t.record_forecasts("AAA", 10, {"arima": 101.0}, _NOW)
            # arima binds, then the unbindable price fails: this call's
            # savepoint is rolled back (both of its rows), logged, swallowed.
            t.record_forecasts("AAA", 30, {"arima": 102.0, "bad": _Unbindable()}, _NOW)
            t.record_forecasts("AAA", 60, {"arima": 103.0}, _NOW)
        horizons = sorted(r[0] for r in sqlite3.connect(t._db_path).execute(
            "SELECT horizon_days FROM forecast_errors").fetchall())
        assert horizons == [10, 60]
        assert conn.commits == 1

    def test_failing_call_without_batch_matches(self, tmp_path):
        """Same failure outside a batch: the same rows survive (today's path)."""
        t = _tracker(tmp_path)
        t.record_forecasts("AAA", 10, {"arima": 101.0}, _NOW)
        t.record_forecasts("AAA", 30, {"arima": 102.0, "bad": _Unbindable()}, _NOW)
        t.record_forecasts("AAA", 60, {"arima": 103.0}, _NOW)
        horizons = sorted(r[0] for r in sqlite3.connect(t._db_path).execute(
            "SELECT horizon_days FROM forecast_errors").fetchall())
        assert horizons == [10, 60]

    def test_nested_batch_joins_outer(self, tmp_path):
        t = _tracker(tmp_path)
        conn = _counting(t)
        with t.batch():
            with t.batch():
                t.record_forecasts("AAA", 10, {"arima": 101.0}, _NOW)
            t.record_forecasts("AAA", 30, {"arima": 102.0}, _NOW)
        assert conn.commits == 1
        assert len(_rows(t)) == 2

    def test_batch_without_writes_takes_no_lock_and_commits_nothing(self, tmp_path):
        t = _tracker(tmp_path)
        conn = _counting(t)
        with t.batch():
            t.pending_count("AAA", 10)
        assert conn.commits == 0
        assert t._lock.acquire()  # not held by anyone
        t._lock.release()


class TestBatchThreads:
    def test_other_threads_cannot_interleave_into_a_batch(self, tmp_path):
        """A's batch writes, then rolls back after B tried to commit its own
        write. If B's statements could land on the shared connection inside
        A's open transaction, B's commit would also commit A's row."""
        t = _tracker(tmp_path)
        a_wrote = threading.Event()
        b_started = threading.Event()
        b_done = threading.Event()

        def _a():
            try:
                with t.batch():
                    t.record_forecasts("AAA", 10, {"arima": 101.0}, _NOW)
                    a_wrote.set()
                    b_started.wait(5)
                    time.sleep(0.3)  # B is now blocked on the tracker lock
                    assert not b_done.is_set()
                    raise RuntimeError("roll A back")
            except RuntimeError:
                pass

        def _b():
            a_wrote.wait(5)
            b_started.set()
            t.record_forecasts("BBB", 10, {"arima": 50.0}, _NOW)
            b_done.set()

        ta, tb = threading.Thread(target=_a), threading.Thread(target=_b)
        ta.start(); tb.start()
        ta.join(10); tb.join(10)
        assert b_done.is_set()
        symbols = [r[0] for r in sqlite3.connect(t._db_path).execute(
            "SELECT symbol FROM forecast_errors").fetchall()]
        assert symbols == ["BBB"]
        timings = t.pop_timings()
        assert timings["lock_contended"] >= 1
        assert timings["lock_wait_s"] > 0.0

    def test_another_threads_rollback_cannot_discard_an_open_batch(self, tmp_path):
        """A failed call on another thread rolls back the shared connection;
        it must wait for (not discard) a batch that is mid-transaction."""
        t = _tracker(tmp_path)
        a_wrote = threading.Event()

        def _a():
            with t.batch():
                t.record_forecasts("AAA", 10, {"arima": 101.0}, _NOW)
                a_wrote.set()
                time.sleep(0.3)
                t.record_forecasts("AAA", 30, {"arima": 102.0}, _NOW)

        def _b():
            a_wrote.wait(5)
            t._safe_rollback()

        ta, tb = threading.Thread(target=_a), threading.Thread(target=_b)
        ta.start(); tb.start()
        ta.join(10); tb.join(10)
        assert len(_rows(t)) == 2

    def test_concurrent_batches_write_all_rows(self, tmp_path):
        bars = _bars()
        t = _tracker(tmp_path)
        symbols = [f"S{i}" for i in range(8)]
        for s in symbols:
            _seed_pending(t, s)
        ref = _tracker(tmp_path, "ref.db")
        for s in symbols:
            _seed_pending(ref, s)
            _symbol_writes(ref, s, bars)

        def _one(sym):
            with t.batch():
                _symbol_writes(t, sym, bars)

        threads = [threading.Thread(target=_one, args=(s,)) for s in symbols]
        for th in threads:
            th.start()
        for th in threads:
            th.join(20)

        def _key(rows):  # ids differ with thread order; compare by content
            return sorted(r[1:] for r in rows)

        assert _key(_rows(t)) == _key(_rows(ref))


# ---------------------------------------------------------------------------
# cycle_bars
# ---------------------------------------------------------------------------

class _FakeStore:
    calls = 0
    frame: pd.DataFrame = None

    def __init__(self, *a, **k):
        pass

    def get_bars(self, symbol, lookback_days=504, **_kw):
        type(self).calls += 1
        from data.historical_store import _trim_to_lookback
        return _trim_to_lookback(type(self).frame.copy(), lookback_days)


@pytest.fixture
def fake_store(monkeypatch):
    import data.historical_store as hs
    _FakeStore.calls = 0
    _FakeStore.frame = _bars()
    monkeypatch.setattr(hs, "HistoricalStore", _FakeStore)
    monkeypatch.setattr(settings, "FORECAST_TRACKER_DUE_DATE_LOOKUP_ENABLED", True)
    monkeypatch.setattr(settings, "BARS_BACKFILL_DAYS", 504)
    return _FakeStore


class TestCycleBars:
    def test_cycle_bars_path_equals_store_path(self, tmp_path, fake_store):
        store_t = _tracker(tmp_path, "store.db")
        cycle_t = _tracker(tmp_path, "cycle.db")
        _seed_pending(store_t)
        _seed_pending(cycle_t)

        store_plan = store_t.plan_actuals("AAA", [10], _NOW)
        assert fake_store.calls == 1
        # Untrimmed, longer cycle frame: trimmed to the same window.
        cycle_plan = cycle_t.plan_actuals("AAA", [10], _NOW, cycle_bars=_cycle(900))
        assert fake_store.calls == 1  # no store read
        assert store_plan == cycle_plan
        assert store_plan["score"]  # something was actually resolved

        store_t.update_actuals("AAA", [10], 120.0, _NOW)
        cycle_t.update_actuals("AAA", [10], 120.0, _NOW, cycle_bars=_cycle(900))
        assert _rows(store_t) == _rows(cycle_t)
        assert fake_store.calls == 2

    def test_substituted_frame_falls_back_to_store(self, tmp_path, fake_store):
        from data.historical_store import SUBSTITUTED_BARS_ATTR
        t = _tracker(tmp_path)
        _seed_pending(t)
        sub = _cycle() * 2.0  # another vendor's scale
        sub.attrs.update(_cycle().attrs)
        sub.attrs[SUBSTITUTED_BARS_ATTR] = {"primary_source": "fmp"}
        plan = t.plan_actuals("AAA", [10], _NOW, cycle_bars=sub)
        assert fake_store.calls == 1
        ref = _tracker(tmp_path, "ref.db")
        _seed_pending(ref)
        assert plan == ref.plan_actuals("AAA", [10], _NOW)

    def test_untagged_frame_falls_back_to_store(self, tmp_path, fake_store):
        """A frame not served by the store path (advisory's direct-provider
        fallback, data_engine's catastrophic fallback) never stands in."""
        t = _tracker(tmp_path)
        _seed_pending(t)
        plan = t.plan_actuals("AAA", [10], _NOW, cycle_bars=_bars(900))
        assert fake_store.calls == 1
        ref = _tracker(tmp_path, "ref.db")
        _seed_pending(ref)
        assert plan == ref.plan_actuals("AAA", [10], _NOW)

    def test_short_frame_falls_back(self, tmp_path, fake_store):
        t = _tracker(tmp_path)
        _seed_pending(t)
        t.plan_actuals("AAA", [10], _NOW, cycle_bars=_cycle(100))
        assert fake_store.calls == 1

    def test_window_wider_than_cycle_fetch_falls_back(self, tmp_path, fake_store, monkeypatch):
        monkeypatch.setattr(settings, "BARS_BACKFILL_DAYS", 300)
        t = _tracker(tmp_path)
        _seed_pending(t)
        t.plan_actuals("AAA", [10], _NOW, cycle_bars=_cycle(900))
        assert fake_store.calls == 1

    def test_cycle_bars_never_turn_on_due_date_scoring(self, tmp_path, fake_store, monkeypatch):
        """Flag off: cycle_bars change nothing (unlike an explicit bars=)."""
        monkeypatch.setattr(settings, "FORECAST_TRACKER_DUE_DATE_LOOKUP_ENABLED", False)
        a, b = _tracker(tmp_path, "a.db"), _tracker(tmp_path, "b.db")
        _seed_pending(a)
        _seed_pending(b)
        assert (a.plan_actuals("AAA", [10], _NOW, actual_price=120.0)
                == b.plan_actuals("AAA", [10], _NOW, actual_price=120.0, cycle_bars=_cycle()))
        assert fake_store.calls == 0


# ---------------------------------------------------------------------------
# generate_forecast: timers + cycle_bars wiring, results unchanged
# ---------------------------------------------------------------------------

@pytest.fixture
def fast_engine_env(monkeypatch):
    monkeypatch.setattr(forecasting_engine, "PROPHET_AVAILABLE", False)
    monkeypatch.setattr(forecasting_engine, "TENSORFLOW_AVAILABLE", False)
    monkeypatch.setattr(settings, "FORECAST_MC_RANDOM_SEED", 7)


def _row(sym="AAA"):
    return {"Symbol": sym, "sector": "Technology", "Price": 150.0}


def _history():
    rng = np.random.default_rng(3)
    idx = pd.bdate_range(end=pd.Timestamp.now().normalize() - pd.Timedelta(days=1), periods=260)
    close = pd.Series(150.0 * np.exp(np.cumsum(rng.normal(0, 0.01, len(idx)))), index=idx)
    df = pd.DataFrame({"Open": close, "High": close, "Low": close, "Close": close,
                       "Volume": 1e6}, index=idx)
    return close, df


def _same(a: dict, b: dict) -> bool:
    if a.keys() != b.keys():
        return False
    for k in a:
        x, y = a[k], b[k]
        if isinstance(x, float) and isinstance(y, float) and math.isnan(x) and math.isnan(y):
            continue
        if x != y:
            return False
    return True


class TestEngineTimers:
    def test_timers_accumulate_pop_once_and_change_nothing(self, tmp_path, fast_engine_env):
        close, df = _history()
        e1 = ForecastingEngine(tracker=_tracker(tmp_path, "e1.db"))
        e2 = ForecastingEngine(tracker=_tracker(tmp_path, "e2.db"))
        r1 = e1.generate_forecast(_row(), 150.0, close, history_df=df)
        with e2.ledger_batch():
            r2 = e2.generate_forecast(_row(), 150.0, close, history_df=df, cycle_bars=df)
        assert _same(r1, r2)
        assert (_rows(e1._tracker, drop=("recorded_at", "forecast_ts"))
                == _rows(e2._tracker, drop=("recorded_at", "forecast_ts")))

        e1.generate_forecast(_row("BBB"), 150.0, close, history_df=df)
        timings = e1.pop_phase_timings()
        assert timings["symbols"] == 2
        sec = timings["seconds"]
        for key in ("total", "fits", "monte_carlo", "garch_sigma", "tracker_write"):
            assert sec.get(key, 0.0) > 0.0, key
        assert sec["total"] >= sec["fits"]
        assert e1.pop_phase_timings() == {"symbols": 0, "seconds": {}}

    def test_update_actuals_gets_the_callers_frame(self, tmp_path, fast_engine_env, monkeypatch):
        close, df = _history()
        t = _tracker(tmp_path)
        seen = {}
        real = t.update_actuals

        def _spy(*a, **k):
            seen.update(k)
            return real(*a, **k)

        monkeypatch.setattr(t, "update_actuals", _spy)
        e = ForecastingEngine(tracker=t)
        e.generate_forecast(_row(), 150.0, close, history_df=df, cycle_bars=df)
        assert seen["cycle_bars"] is df
        # Callers other than ForecastingStep pass nothing: the tracker keeps
        # its own store read (history_df is NOT reused implicitly).
        seen.clear()
        e.generate_forecast(_row(), 150.0, close, history_df=df)
        assert seen["cycle_bars"] is None

    def test_engine_without_init_still_forecasts(self, fast_engine_env):
        """Timers are getattr-guarded: an engine built without __init__ never
        breaks on them."""
        e = ForecastingEngine.__new__(ForecastingEngine)
        e._tracker = None
        e.sector_configs = ForecastingEngine().sector_configs
        e._guard_lock = threading.Lock()
        e._guard_stats = {}
        close, df = _history()
        out = e.generate_forecast(_row(), 150.0, close, history_df=df)
        assert math.isfinite(out["Forecast_30"])
        assert e.pop_phase_timings() == {"symbols": 0, "seconds": {}}


# ---------------------------------------------------------------------------
# ForecastingStep: cycle_bars handed through, one phase line per cycle
# ---------------------------------------------------------------------------

class _Recorder:
    def __init__(self):
        self.infos = []

    def info(self, msg, *args):
        self.infos.append(msg % args if args else msg)

    def debug(self, *a, **k):
        pass

    def warning(self, *a, **k):
        pass

    def error(self, *a, **k):
        pass


class _StubEngine(ForecastingEngine):
    """Real engine (timers, ledger_batch) with a cheap generate_forecast that
    makes the same ledger calls the real one does."""

    def generate_forecast(self, row, price, history_series, history_df=None,
                          precomputed_garch_term_structure=None, *, persist=True,
                          cycle_bars=None):
        self.seen_cycle_bars.append(cycle_bars)
        self._count_phase_symbol()
        sym = row["Symbol"]
        with self._phase("fits"):
            pass
        if persist:
            with self._phase("tracker_write"):
                self._tracker.update_actuals(sym, [10, 30, 60, 90], price, _NOW,
                                             cycle_bars=cycle_bars)
                for h in (10, 30, 60, 90):
                    self._tracker.record_forecasts(sym, h, {"arima": price + h, "naive": price}, _NOW)
        out = {"Target_Days": 60, "ARIMA": price, "MC_Target": price,
               "MC_Lower": price, "MC_Upper": price}
        for h in (10, 30, 60, 90):
            out[f"Forecast_{h}"] = price
            out[f"Forecast_{h}_Is_Fallback"] = False
        return out


def _step_ctx(engine, symbols):
    from main_orchestrator import EngineContext
    from pipeline.context import RunContext
    df = pd.DataFrame({"Symbol": symbols, "Price": [100.0] * len(symbols),
                       "sector": ["Technology"] * len(symbols)})
    return RunContext(
        force_account=False,
        started_at=datetime.now(timezone.utc),
        watchlist_file="watchlist.txt",
        fetch_account_snapshot_fn=lambda *a, **k: None,
        build_macro_dto_fn=lambda: None,
        get_provider_fn=lambda: None,
        fetch_bars_fn=lambda *a, **k: {},
        build_context_extras_fn=lambda *a, **k: {},
        advisory_evaluate_fn=lambda *a, **k: None,
        symbols=list(symbols),
        dashboard_df=df,
        tech_raw={},
        context_extras={},
        engine_context=EngineContext(forecasting_engine=engine),
    )


class TestForecastingStep:
    @pytest.mark.parametrize("workers", [1, 4])
    def test_cycle_bars_passed_and_one_phase_line(self, tmp_path, monkeypatch, workers):
        import pipeline.production_steps as ps
        rec = _Recorder()
        monkeypatch.setattr(ps, "telemetry", rec)
        monkeypatch.setattr(settings, "FORECAST_MAX_CONCURRENCY", workers)
        tracker = _tracker(tmp_path)
        engine = _StubEngine(tracker=tracker)
        engine.seen_cycle_bars = []
        symbols = ["AAA", "BBB", "CCC"]
        ctx = _step_ctx(engine, symbols)
        ctx.tech_raw = {"AAA": _cycle(300)}
        ps.ForecastingStep().run(ctx)
        # The step hands each symbol's cycle frame through as cycle_bars.
        assert sum(1 for f in engine.seen_cycle_bars if f is ctx.tech_raw["AAA"]) == 1
        assert sum(1 for f in engine.seen_cycle_bars if f is None) == 2

        lines = [m for m in rec.infos if m.startswith("Forecasting phases")]
        assert len(lines) == 1
        assert "3 symbols" in lines[0]
        # No per-symbol ledger batch (review 2026-11-24): each ledger call
        # commits on its own, so more than one commit per symbol.
        assert "commits)" in lines[0]
        assert len(_rows(tracker)) == 3 * 4 * 2
        # Popped: nothing left over for the next cycle.
        assert engine.pop_phase_timings()["symbols"] == 0
        assert tracker.pop_timings()["commits"] == 0

    def test_non_engine_double_gets_no_timings(self, monkeypatch):
        import pipeline.production_steps as ps
        from unittest.mock import MagicMock
        assert ps._pop_forecast_phase_timings(MagicMock()) == ({}, {})
