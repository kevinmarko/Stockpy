"""Backlog C1: forecast-ledger reads and writes moved out of the worker pool.

``ForecastingEngine.prefetch_ledger`` (actualize, then read) runs before the
pool, ``generate_forecast(ledger=, record_sink=, forecast_now=)`` computes with
no ledger I/O, and ``flush_ledger_records`` writes after it. These tests pin
that the forecasts and the ledger end up identical to the inline path, that
actualization still precedes the reads, and the write-time persist check.
Docs: ``docs/known_issues/forecast_tracker_lock_contention_2026_11.md``.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

import forecasting_engine
from forecasting.forecast_tracker import CYCLE_BARS_FROM_STORE_ATTR, ForecastTracker
from forecasting_engine import ForecastingEngine, LedgerSnapshot

SYMBOLS = ("AAA", "BBB", "CCC")
NOW = datetime.now(timezone.utc).replace(microsecond=0)


@pytest.fixture(autouse=True)
def _fast_and_on(monkeypatch):
    from settings import settings as _settings

    monkeypatch.setattr(forecasting_engine, "PROPHET_AVAILABLE", False)
    monkeypatch.setattr(forecasting_engine, "TENSORFLOW_AVAILABLE", False)
    monkeypatch.setattr(_settings, "FORECAST_SKILL_WEIGHTING_ENABLED", True)
    monkeypatch.setattr(_settings, "FORECAST_SKILL_WINDOW_DAYS", 365)
    monkeypatch.setattr(_settings, "FORECAST_SKILL_MIN_OBS", 3)


def _bars(seed: int, days_back: int = 400) -> pd.DataFrame:
    end = pd.Timestamp(NOW.date()) - pd.Timedelta(days=1)
    idx = pd.bdate_range(end - pd.Timedelta(days=days_back), end)
    rng = np.random.default_rng(seed)
    close = 100.0 * np.exp(np.cumsum(rng.normal(0, 0.01, len(idx))))
    df = pd.DataFrame({"Open": close, "High": close * 1.01, "Low": close * 0.99,
                       "Close": close, "Volume": 1e6}, index=idx)
    df.attrs[CYCLE_BARS_FROM_STORE_ATTR] = True
    return df


def _seed(db: str) -> None:
    """Scored rows (skill weights, gate stats) and one pending row per symbol
    that matures this cycle (update_actuals must score it before the reads)."""
    t = ForecastTracker(db_path=db)
    for i, sym in enumerate(SYMBOLS):
        # Ten 10-day forecasts that mature this cycle with a very wrong ARIMA,
        # so scoring them (or not) moves this cycle's skill weights.
        for k in range(10):
            t.record_forecasts(sym, 10, {"arima": 160.0 + i + k, "naive": 100.0},
                               NOW - timedelta(days=40 + k))
    conn = sqlite3.connect(db)
    try:
        for sym in SYMBOLS:
            for h in (10, 30, 60, 90):
                for model, sq in (("arima", 4.0), ("naive", 9.0), ("monte_carlo", 1.0)):
                    for k in range(6):
                        ts = (NOW - timedelta(days=200 + k)).isoformat()
                        conn.execute(
                            "INSERT INTO forecast_errors (symbol, model_name, horizon_days, forecast_ts, "
                            "forecast_price, actual_price, squared_error, recorded_at) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                            (sym, model, h, ts, 100.0, 100.0, sq, ts))
        conn.commit()
    finally:
        conn.close()


def _rows(db: str):
    conn = sqlite3.connect(db)
    try:
        cur = conn.execute("SELECT * FROM forecast_errors ORDER BY id")
        cols = [d[0] for d in cur.description]
        keep = [i for i, c in enumerate(cols) if c != "recorded_at"]
        return [tuple(r[i] for i in keep) for r in cur.fetchall()]
    finally:
        conn.close()


def _inputs():
    out = []
    for i, sym in enumerate(SYMBOLS):
        bars = _bars(seed=i)
        row = {"Symbol": sym, "sector": "Technology", "Price": float(bars["Close"].iloc[-1])}
        out.append((row, bars))
    return out


def _call(fe, row, bars, **kw):
    np.random.seed(42)
    return fe.generate_forecast(row, row["Price"], bars["Close"], history_df=bars,
                                cycle_bars=bars, **kw)


def _same(a, b) -> bool:
    if a.keys() != b.keys():
        return False
    for k in a:
        x, y = a[k], b[k]
        if isinstance(x, float) and isinstance(y, float):
            if not (x == y or (np.isnan(x) and np.isnan(y))):
                return False
        elif x != y:
            return False
    return True


@pytest.mark.parametrize("gate_live", [False, True])
def test_buffered_path_is_identical_to_inline(tmp_path, monkeypatch, gate_live):
    # gate_live: the naive gate decides the published value, so a read taken
    # before this cycle's actualization would change Forecast_10 (it does:
    # the seeded ARIMA rows flip from ties to losses once scored).
    from settings import settings as _settings
    monkeypatch.setattr(_settings, "FORECAST_NAIVE_GATE_ENABLED", gate_live)
    db_old, db_new = str(tmp_path / "old.db"), str(tmp_path / "new.db")
    _seed(db_old)
    _seed(db_new)
    inputs = _inputs()

    old = ForecastingEngine(tracker=ForecastTracker(db_path=db_old))
    old_out = {r["Symbol"]: _call(old, r, b, forecast_now=NOW) for r, b in inputs}

    new = ForecastingEngine(tracker=ForecastTracker(db_path=db_new))
    snaps = new.prefetch_ledger([(r, r["Price"], b, True) for r, b in inputs], NOW)
    assert set(snaps) == set(SYMBOLS) and all(s.actualized for s in snaps.values())
    sink: list = []
    new_out = {r["Symbol"]: _call(new, r, b, ledger=snaps[r["Symbol"]], record_sink=sink,
                                  forecast_now=NOW) for r, b in inputs}
    # Nothing written by the pool itself.
    before_flush = _rows(db_new)
    stats = new.flush_ledger_records(sink, persist=True)
    assert stats == {"written": len(sink), "dropped": 0, "failed": 0} and sink

    for sym in SYMBOLS:
        assert _same(old_out[sym], new_out[sym]), sym
    assert _rows(db_old) == _rows(db_new)
    assert len(before_flush) < len(_rows(db_new))


def test_actualize_runs_before_the_reads(tmp_path, monkeypatch):
    db = str(tmp_path / "l.db")
    _seed(db)
    fe = ForecastingEngine(tracker=ForecastTracker(db_path=db))
    order = []
    for name in ("update_actuals", "naive_gate_stats", "mc_band_calibration", "get_skill_weights",
                 "naive_gate_stats_many", "mc_band_calibration_many", "get_skill_weights_many"):
        real = getattr(fe._tracker, name)

        def wrap(*a, _n=name, _r=real, **k):
            order.append((_n, a[0]))
            return _r(*a, **k)
        monkeypatch.setattr(fe._tracker, name, wrap)
    inputs = _inputs()
    fe.prefetch_ledger([(r, r["Price"], b, True) for r, b in inputs], NOW)
    first_read = min(i for i, (n, _) in enumerate(order) if n != "update_actuals")
    assert [s for n, s in order[:first_read]] == list(SYMBOLS)  # every symbol actualized first
    assert all(n != "update_actuals" for n, _ in order[first_read:])
    # The reads are the multi-symbol ones: one call each (per horizon for the weights).
    reads = [n for n, _ in order[first_read:]]
    assert reads.count("naive_gate_stats_many") == 1 and reads.count("mc_band_calibration_many") == 1
    assert reads.count("get_skill_weights_many") == 4
    # The matured row was scored, so the read saw it.
    conn = sqlite3.connect(db)
    try:
        pending = conn.execute("SELECT COUNT(*) FROM forecast_errors WHERE actual_price IS NULL").fetchone()[0]
    finally:
        conn.close()
    assert pending == 0


def test_non_persisting_prefetch_reads_but_never_actualizes(tmp_path, monkeypatch):
    db = str(tmp_path / "l.db")
    _seed(db)
    fe = ForecastingEngine(tracker=ForecastTracker(db_path=db))
    calls = []
    monkeypatch.setattr(fe._tracker, "update_actuals", lambda *a, **k: calls.append(a))
    snaps = fe.prefetch_ledger([(r, r["Price"], b, False) for r, b in _inputs()], NOW)
    assert calls == [] and all(not s.actualized for s in snaps.values())


def test_one_failing_actualize_never_rolls_back_the_others(tmp_path, monkeypatch):
    db = str(tmp_path / "l.db")
    _seed(db)
    fe = ForecastingEngine(tracker=ForecastTracker(db_path=db))
    real = fe._tracker.update_actuals

    def flaky(sym, *a, **k):
        if sym == "BBB":
            raise RuntimeError("boom")
        return real(sym, *a, **k)
    monkeypatch.setattr(fe._tracker, "update_actuals", flaky)
    snaps = fe.prefetch_ledger([(r, r["Price"], b, True) for r, b in _inputs()], NOW)
    assert set(snaps) == set(SYMBOLS)  # BBB still gets its reads
    conn = sqlite3.connect(db)
    try:
        pend = dict(conn.execute("SELECT symbol, COUNT(*) FROM forecast_errors WHERE actual_price IS NULL "
                                 "GROUP BY symbol").fetchall())
    finally:
        conn.close()
    assert pend == {"BBB": 20}  # its arima + naive rows stay pending; AAA and CCC are scored


def _pending(db: str) -> dict:
    conn = sqlite3.connect(db)
    try:
        return dict(conn.execute("SELECT symbol, COUNT(*) FROM forecast_errors WHERE actual_price IS NULL "
                                 "GROUP BY symbol").fetchall())
    finally:
        conn.close()


def test_should_write_false_after_first_symbol_stops_actualizing(tmp_path):
    db = str(tmp_path / "l.db")
    _seed(db)
    fe = ForecastingEngine(tracker=ForecastTracker(db_path=db))
    calls = []

    def gate():
        calls.append(1)
        return len(calls) <= 1  # abandoned after the first symbol
    snaps = fe.prefetch_ledger([(r, r["Price"], b, True) for r, b in _inputs()], NOW, should_write=gate)
    assert _pending(db) == {"BBB": 20, "CCC": 20}  # only AAA was scored
    assert snaps["AAA"].actualized is True
    assert snaps["BBB"].actualized is False and snaps["CCC"].actualized is False


def test_flush_writes_nothing_when_persist_is_false(tmp_path):
    db = str(tmp_path / "l.db")
    _seed(db)
    fe = ForecastingEngine(tracker=ForecastTracker(db_path=db))
    before = _rows(db)
    records = [(("AAA", 10, {"arima": 1.0}, NOW), {"model_bounds": None})]
    assert fe.flush_ledger_records(records, persist=False) == {"written": 0, "dropped": 1, "failed": 0}
    assert _rows(db) == before


def test_failing_batch_falls_back_to_per_call_writes(tmp_path, monkeypatch):
    import contextlib
    db = str(tmp_path / "l.db")
    fe = ForecastingEngine(tracker=ForecastTracker(db_path=db))

    @contextlib.contextmanager
    def bad_batch():
        yield
        raise RuntimeError("commit failed")
    monkeypatch.setattr(fe, "ledger_batch", bad_batch)
    records = [((s, 10, {"arima": 100.0, "naive": 100.0}, NOW), {"model_bounds": None}) for s in SYMBOLS]
    stats = fe.flush_ledger_records(records, persist=True)
    assert stats["written"] == len(records) and stats["failed"] == 0
    assert {r[1] for r in _rows(db)} == set(SYMBOLS)


def test_failed_batch_commit_is_retried_call_by_call(tmp_path, monkeypatch):
    """ForecastTracker.batch() swallows a failed final commit (database
    locked, disk full) and rolls the whole batch back; the flush must notice
    and write every record on its own instead of reporting them written."""
    db = str(tmp_path / "l.db")
    tracker = ForecastTracker(db_path=db)
    fe = ForecastingEngine(tracker=tracker)
    real = tracker._timed_commit
    raised = []

    def flaky(conn):
        state = getattr(tracker._batch_local, "state", None)
        if state is not None and state.holding and not raised:
            raised.append(1)
            raise sqlite3.OperationalError("database is locked")
        return real(conn)
    monkeypatch.setattr(tracker, "_timed_commit", flaky)
    records = [((s, 10, {"arima": 100.0, "naive": 100.0}, NOW), {"model_bounds": None}) for s in SYMBOLS]
    stats = fe.flush_ledger_records(records, persist=True)
    assert raised == [1]  # the batch's one commit did fail
    assert stats == {"written": len(records), "dropped": 0, "failed": 0}
    rows = _rows(db)
    assert {r[1] for r in rows} == set(SYMBOLS)
    assert len(rows) == 2 * len(SYMBOLS)


def test_one_failing_record_counts_as_failed(tmp_path, monkeypatch):
    """record_forecasts catches its own errors; the flush counts its result,
    so a call rolled back to its savepoint inside the batch is failed, not
    written, and the batch's other calls still commit."""
    import sqlite3
    from decimal import Decimal

    # sqlite cannot bind a Decimal, unless peewee (imported with yfinance by
    # other tests in the same process) registered its global adapter: drop it
    # so the result never depends on test order.
    monkeypatch.delitem(sqlite3.adapters, (Decimal, sqlite3.PrepareProtocol), raising=False)
    db = str(tmp_path / "l.db")
    fe = ForecastingEngine(tracker=ForecastTracker(db_path=db))
    records = [((s, 10, {"naive": 100.0, "arima": Decimal("1") if s == "BBB" else 100.0}, NOW),
                {"model_bounds": None}) for s in SYMBOLS]
    stats = fe.flush_ledger_records(records, persist=True)
    assert stats == {"written": len(records) - 1, "dropped": 0, "failed": 1}
    assert {r[1] for r in _rows(db)} == set(SYMBOLS) - {"BBB"}


def test_snapshot_replaces_the_live_reads(tmp_path, monkeypatch):
    db = str(tmp_path / "l.db")
    _seed(db)
    fe = ForecastingEngine(tracker=ForecastTracker(db_path=db))
    (row, bars), = _inputs()[:1]
    snap = fe.prefetch_ledger([(row, row["Price"], bars, True)], NOW)[row["Symbol"]]
    for name in ("update_actuals", "naive_gate_stats", "mc_band_calibration", "get_skill_weights",
                 "record_forecasts"):
        monkeypatch.setattr(fe._tracker, name,
                            lambda *a, _n=name, **k: (_ for _ in ()).throw(AssertionError(_n)))
    sink: list = []
    out = _call(fe, row, bars, ledger=snap, record_sink=sink, forecast_now=NOW)
    assert out["Forecast_10"] > 0 and sink


def test_without_the_new_keywords_the_engine_reads_inline(tmp_path, monkeypatch):
    db = str(tmp_path / "l.db")
    _seed(db)
    fe = ForecastingEngine(tracker=ForecastTracker(db_path=db))
    seen = []
    for name in ("update_actuals", "naive_gate_stats", "record_forecasts"):
        real = getattr(fe._tracker, name)
        monkeypatch.setattr(fe._tracker, name, lambda *a, _n=name, _r=real, **k: (seen.append(_n), _r(*a, **k))[1])
    (row, bars), = _inputs()[:1]
    _call(fe, row, bars)
    assert seen[0] == "update_actuals" and "naive_gate_stats" in seen and "record_forecasts" in seen


def test_snapshot_is_frozen():
    s = LedgerSnapshot("AAA", NOW, True, {}, {})
    with pytest.raises(Exception):
        s.symbol = "BBB"  # type: ignore[misc]


# -- the step wiring ----------------------------------------------------------------

def _step_ctx(engine, inputs):
    from main_orchestrator import EngineContext
    from pipeline.context import RunContext
    df = pd.DataFrame([r for r, _ in inputs])
    return RunContext(
        force_account=False, started_at=datetime.now(timezone.utc), watchlist_file="watchlist.txt",
        fetch_account_snapshot_fn=lambda *a, **k: None, build_macro_dto_fn=lambda: None,
        get_provider_fn=lambda: None, fetch_bars_fn=lambda *a, **k: {},
        build_context_extras_fn=lambda *a, **k: {}, advisory_evaluate_fn=lambda *a, **k: None,
        symbols=[r["Symbol"] for r, _ in inputs], dashboard_df=df,
        tech_raw={r["Symbol"]: b for r, b in inputs}, context_extras={},
        engine_context=EngineContext(forecasting_engine=engine),
    )


class _Rec:
    def __init__(self):
        self.infos = []

    def info(self, msg, *a, **k):
        self.infos.append(msg % a if a else msg)

    def __getattr__(self, name):
        return lambda *a, **k: None


@pytest.mark.parametrize("workers", [1, 3])
def test_step_writes_once_after_the_pool(tmp_path, monkeypatch, workers):
    import pipeline.production_steps as ps
    from settings import settings as _settings
    rec = _Rec()
    monkeypatch.setattr(ps, "telemetry", rec)
    monkeypatch.setattr(_settings, "FORECAST_MAX_CONCURRENCY", workers)
    db = str(tmp_path / "l.db")
    _seed(db)
    tracker = ForecastTracker(db_path=db)
    fe = ForecastingEngine(tracker=tracker)
    inputs = _inputs()
    before = len(_rows(db))
    ctx = _step_ctx(fe, inputs)
    ps.ForecastingStep().run(ctx)
    lines = [m for m in rec.infos if m.startswith("Forecast ledger phases")]
    assert len(lines) == 1 and "3 symbols" in lines[0] and " 0 dropped" in lines[0]
    assert len(_rows(db)) > before
    assert ctx.dashboard_df["Forecast_30"].notna().all()
    # One commit for all the buffered records (the flush batch), plus one per
    # symbol's update_actuals: not one per record_forecasts call.
    commits = tracker.pop_timings()["commits"]
    assert commits <= len(SYMBOLS) + 1


def test_step_abandoned_before_the_flush_writes_no_records(tmp_path, monkeypatch):
    import pipeline.production_steps as ps
    rec = _Rec()
    monkeypatch.setattr(ps, "telemetry", rec)
    monkeypatch.setattr(ps, "should_persist", lambda ctx: False)  # abandoned during the pool
    db = str(tmp_path / "l.db")
    _seed(db)
    fe = ForecastingEngine(tracker=ForecastTracker(db_path=db))
    inputs = _inputs()
    recorded_before = {r for r in _rows(db)}
    ps.ForecastingStep().run(_step_ctx(fe, inputs))
    # Actualization (before the pool, while persisting was allowed) happened;
    # no new forecast row was inserted.
    assert len(_rows(db)) == len(recorded_before)
    assert any("not written" in m for m in rec.infos)


def test_step_abandoned_during_prefetch_stops_actualization(tmp_path, monkeypatch):
    import pipeline.production_steps as ps
    monkeypatch.setattr(ps, "telemetry", _Rec())
    db = str(tmp_path / "l.db")
    _seed(db)
    fe = ForecastingEngine(tracker=ForecastTracker(db_path=db))
    real = fe._ledger_update_actuals
    state = {"abandoned": False}

    def flip_after_first(*a, **k):
        real(*a, **k)
        state["abandoned"] = True  # the step times out during the serial prefetch
    monkeypatch.setattr(fe, "_ledger_update_actuals", flip_after_first)
    monkeypatch.setattr(ps, "is_cycle_abandoned", lambda ctx: state["abandoned"])
    monkeypatch.setattr(ps, "should_persist", lambda ctx: not state["abandoned"])
    ps.ForecastingStep().run(_step_ctx(fe, _inputs()))
    assert _pending(db) == {"BBB": 20, "CCC": 20}


def test_snapshot_equals_a_live_read_after_actualization(tmp_path):
    # The value-level form of the ordering rule: every snapshot equals what the
    # inline path would read from the ledger once this cycle's outcomes are
    # scored (the seeded ARIMA rows go from ties to losses when scored).
    db = str(tmp_path / "l.db")
    _seed(db)
    fe = ForecastingEngine(tracker=ForecastTracker(db_path=db))
    inputs = _inputs()
    snaps = fe.prefetch_ledger([(r, r["Price"], b, True) for r, b in inputs], NOW)
    gate = fe._read_naive_gate_settings()
    for row, _bars_ in inputs:
        sym = row["Symbol"]
        live_gate = fe._ledger_gate_stats(sym, [10, 30, 60, 90], gate["window_days"], NOW)
        assert snaps[sym].gate_stats == live_gate
        arima10 = (live_gate["by_horizon"].get(10) or {}).get("arima") or {}
        assert arima10.get("losses", 0) >= 10  # the scored rows are in the read
        assert snaps[sym].skill_weights_by_h == {h: fe._ledger_skill_weights(sym, h) for h in (10, 30, 60, 90)}


# -- multi-symbol reads equal the single-symbol reads ---------------------------------

def _rich_ledger(db: str, n_symbols: int = 5) -> list:
    """A ledger with scored rows for several models and horizons, Monte Carlo
    bounds, a sub-$1 symbol and one symbol with no rows at all."""
    t = ForecastTracker(db_path=db)
    syms = [f"R{i:03d}" for i in range(n_symbols)] + ["PENNY"]
    rng = np.random.default_rng(7)
    for j, sym in enumerate(syms):
        base = 0.5 if sym == "PENNY" else 100.0 + j
        for k in range(45):
            ts = NOW - timedelta(days=30 + k)
            for h in (10, 30, 60):
                t.record_forecasts(
                    sym, h, {"arima": base * (1 + rng.normal(0, 0.05)), "naive": base,
                             "monte_carlo": base * (1 + rng.normal(0, 0.03))}, ts,
                    model_bounds={"monte_carlo": (base * 0.9, base * 1.1)})
    conn = sqlite3.connect(db)
    try:  # score everything at a price near base
        conn.execute("UPDATE forecast_errors SET actual_price = forecast_price * 1.02, "
                     "squared_error = (forecast_price * 0.02) * (forecast_price * 0.02)")
        conn.commit()
    finally:
        conn.close()
    return syms + ["NOROWS"]


def test_many_reads_equal_single_reads(tmp_path):
    db = str(tmp_path / "rich.db")
    syms = _rich_ledger(db)
    t = ForecastTracker(db_path=db)
    many_gate = t.naive_gate_stats_many(syms, [10, 30, 60, 90], 90, NOW)
    for s in syms:
        assert many_gate[s] == t.naive_gate_stats(s, [10, 30, 60, 90], 90, NOW), s
    hz = {s: ([10, 30] if i % 2 else [10, 30, 60, 90]) for i, s in enumerate(syms)}
    many_band = t.mc_band_calibration_many(hz, NOW)
    for s in syms:
        assert many_band[s] == t.mc_band_calibration(s, hz[s], NOW), s
    for h in (10, 30, 60, 90):
        many_w = t.get_skill_weights_many(syms, h, window_days=365, min_obs=3)
        for s in syms:
            assert many_w[s] == t.get_skill_weights(s, h, window_days=365, min_obs=3), (s, h)
    # The reads see real data (not a vacuous equality of empties).
    assert any(many_gate[s]["by_horizon"][10] for s in syms)
    assert any(t.get_skill_weights_many(syms, 10, window_days=365, min_obs=3)[s] for s in syms)


def test_many_reads_chunk_past_the_bind_limit(tmp_path, monkeypatch):
    db = str(tmp_path / "chunk.db")
    syms = _rich_ledger(db, n_symbols=3)
    t = ForecastTracker(db_path=db)
    monkeypatch.setattr(ForecastTracker, "_BULK_SYMBOL_CHUNK", 2)  # force several chunks
    full = syms + [f"ZZ{i}" for i in range(5)]
    g = t.naive_gate_stats_many(full, [10, 30], 90, NOW)
    w = t.get_skill_weights_many(full, 10, window_days=365, min_obs=3)
    b = t.mc_band_calibration_many({s: [10, 30] for s in full}, NOW)
    for s in full:
        assert g[s] == t.naive_gate_stats(s, [10, 30], 90, NOW)
        assert w[s] == t.get_skill_weights(s, 10, window_days=365, min_obs=3)
        assert b[s] == t.mc_band_calibration(s, [10, 30], NOW)


class _FlakyConn:
    """Wraps the tracker's connection; ``execute`` raises 'database is locked'
    on a ledger read when ``fail(params)`` says so (never on a PRAGMA)."""

    def __init__(self, conn, fail):
        self._conn, self._fail = conn, fail

    def execute(self, sql, params=()):
        if "FROM forecast_errors" in sql and self._fail(list(params)):
            raise sqlite3.OperationalError("database is locked")
        return self._conn.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def _flaky(monkeypatch, t, fail):
    real = t._get_conn
    monkeypatch.setattr(t, "_get_conn", lambda: _FlakyConn(real(), fail))


def _single_reads(t, syms):
    g = {s: t.naive_gate_stats(s, [10, 30], 90, NOW) for s in syms}
    b = {s: t.mc_band_calibration(s, [10, 30], NOW) for s in syms}
    w = {s: t.get_skill_weights(s, 10, window_days=365, min_obs=3) for s in syms}
    return g, b, w


def test_a_bulk_query_that_fails_once_is_retried_symbol_by_symbol(tmp_path, monkeypatch):
    """One transient failure of a multi-symbol query must not degrade every
    symbol: the chunk is re-read one symbol at a time, so the results equal
    the single-symbol reads."""
    db = str(tmp_path / "e.db")
    syms = _rich_ledger(db, n_symbols=3)
    t = ForecastTracker(db_path=db)
    g0, b0, w0 = _single_reads(t, syms)
    assert any(g0[s]["by_horizon"][10] for s in syms) and any(w0.values())
    state = {"failed": 0}
    sym_set = set(syms)

    def fail_first_multi(params):
        if state["failed"] == 0 and sum(1 for p in params if p in sym_set) > 1:
            state["failed"] = 1
            return True
        return False

    _flaky(monkeypatch, t, fail_first_multi)
    assert t.naive_gate_stats_many(syms, [10, 30], 90, NOW) == g0
    assert state["failed"] == 1
    state["failed"] = 0
    assert t.mc_band_calibration_many({s: [10, 30] for s in syms}, NOW) == b0
    assert state["failed"] == 1
    state["failed"] = 0
    assert t.get_skill_weights_many(syms, 10, window_days=365, min_obs=3) == w0
    assert state["failed"] == 1


def test_only_the_symbol_whose_own_read_fails_gets_the_error_shape(tmp_path, monkeypatch):
    db = str(tmp_path / "e1.db")
    syms = _rich_ledger(db, n_symbols=3)
    t = ForecastTracker(db_path=db)
    g0, b0, w0 = _single_reads(t, syms)
    bad = "R001"
    assert g0[bad]["by_horizon"][10] and w0[bad]
    _flaky(monkeypatch, t, lambda params: bad in params)
    g = t.naive_gate_stats_many(syms, [10, 30], 90, NOW)
    b = t.mc_band_calibration_many({s: [10, 30] for s in syms}, NOW)
    w = t.get_skill_weights_many(syms, 10, window_days=365, min_obs=3)
    assert g[bad] == {"by_horizon": {10: {}, 30: {}}, "reason": "error"}
    assert b[bad] == {"by_horizon": {h: {"scale": 1.0, "n": 0, "n_eff": 0, "reason": "error"}
                                     for h in (10, 30)}, "reason": "error"}
    assert w[bad] == {}
    for s in syms:
        if s != bad:
            assert (g[s], b[s], w[s]) == (g0[s], b0[s], w0[s]), s
    # The single-symbol API keeps its contract: never raises, same error shapes.
    assert t.naive_gate_stats(bad, [10, 30], 90, NOW) == g[bad]
    assert t.mc_band_calibration(bad, [10, 30], NOW) == b[bad]
    assert t.get_skill_weights(bad, 10, window_days=365, min_obs=3) == {}


def test_a_dead_connection_marks_every_symbol_error(tmp_path, monkeypatch):
    db = str(tmp_path / "e2.db")
    syms = _rich_ledger(db, n_symbols=2)
    t = ForecastTracker(db_path=db)

    def boom():
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(t, "_get_conn", boom)
    g = t.naive_gate_stats_many(syms, [10], 90, NOW)
    assert all(v["reason"] == "error" for v in g.values())
    b = t.mc_band_calibration_many({s: [10] for s in syms}, NOW)
    assert all(v["reason"] == "error" and v["by_horizon"][10]["scale"] == 1.0 for v in b.values())
    assert t.get_skill_weights_many(syms, 10, window_days=365, min_obs=3) == {s: {} for s in syms}


def test_skill_weights_many_reads_the_window_as_of_the_given_time(tmp_path):
    db = str(tmp_path / "asof.db")
    syms = _rich_ledger(db, n_symbols=2)  # rows made NOW-30d .. NOW-74d
    t = ForecastTracker(db_path=db)
    at_now = t.get_skill_weights_many(syms, 10, window_days=60, min_obs=3, as_of=NOW)
    assert any(at_now.values())
    # Anchored a year later, the window holds none of those rows.
    later = t.get_skill_weights_many(syms, 10, window_days=60, min_obs=3,
                                     as_of=NOW + timedelta(days=365))
    assert later == {s: {} for s in syms}


def test_prefetch_passes_now_utc_to_the_skill_read(tmp_path, monkeypatch):
    fe = ForecastingEngine(tracker=ForecastTracker(db_path=str(tmp_path / "p.db")))
    seen = []
    real = fe._tracker.get_skill_weights_many

    def spy(*a, **kw):
        seen.append(kw.get("as_of"))
        return real(*a, **kw)
    monkeypatch.setattr(fe._tracker, "get_skill_weights_many", spy)
    row, bars = _inputs()[0]
    fe.prefetch_ledger([(row, row["Price"], bars, False)], NOW)
    assert seen and all(x == NOW for x in seen)
