"""
tests/test_cnn_lstm_archived_not_called.py
==========================================
The CNN-LSTM forecaster is archived (2026-12, PR A of
``.claude/cnn_lstm_archive_implementation_plan.md``): ``generate_forecast`` no
longer fits or runs it, the forecast ledger gets no new ``cnn_lstm`` rows, and
the naive gate rejects it as retired whatever its old stats say.

* ``generate_forecast`` never calls ``run_cnn_lstm_forecast`` even with
  TensorFlow "available", still succeeds, records no ``cnn_lstm`` row (never a
  fabricated 0.0) and the ``cnn_lstm`` phase time is 0;
* parity: every published column and every ledger row equals the engine on a
  host without TensorFlow (the path every such host already ran), including
  when the ledger holds stats that would once have admitted CNN-LSTM;
* gate: stats that would admit ``cnn_lstm`` give "retired (archived 2026-12)",
  the other admitted models' weights still sum to 1, and the historical model
  name stays readable (``ALL_MODEL_NAMES``).
"""
from __future__ import annotations

import math
import sqlite3
from contextlib import closing

import numpy as np
import pandas as pd
import pytest

import forecasting_engine
from forecasting.forecast_tracker import (
    ALL_MODEL_NAMES,
    GATE_REASON_RETIRED,
    MODEL_ARIMA,
    MODEL_CNN_LSTM,
    MODEL_MONTE_CARLO,
    RETIRED_MODEL_NAMES,
    ForecastTracker,
    compute_naive_gate,
)
from forecasting_engine import ForecastingEngine
from settings import settings

HORIZONS = (10, 30, 60, 90)
TERM_STRUCTURE = {10: 0.30, 30: 0.30, 60: 0.30, 90: 0.30}


def _price_series(n: int = 260, seed: int = 3, start: float = 50.0) -> pd.Series:
    rng = np.random.RandomState(seed)
    dates = pd.date_range("2024-01-01", periods=n, freq="B")
    return pd.Series(start * np.exp(np.cumsum(rng.normal(0.0003, 0.015, n))), index=dates, name="Close")


def _stats(n: int, med: float, naive_med: float) -> dict:
    return {"n": n, "n_eff": n, "median_abs_log_error": med, "naive_median_abs_log_error": naive_med}


def _today_et() -> str:
    return pd.Timestamp.now(tz="America/New_York").strftime("%Y-%m-%d")


def _ledger_rows(db: str, day: str) -> dict:
    with closing(sqlite3.connect(db)) as conn, conn:
        return {
            (m, h): (price, lo, hi)
            for m, h, price, lo, hi in conn.execute(
                "SELECT model_name, horizon_days, forecast_price, forecast_lower, forecast_upper "
                "FROM forecast_errors WHERE forecast_day = ?", (day,),
            ).fetchall()
        }


def _same(a, b) -> bool:
    if isinstance(a, float) and isinstance(b, float):
        return (math.isnan(a) and math.isnan(b)) or a == b
    return a == b


@pytest.fixture(autouse=True)
def _deterministic_engine(monkeypatch):
    monkeypatch.setattr(forecasting_engine, "PROPHET_AVAILABLE", False)
    monkeypatch.setattr(settings, "FORECAST_CLAMP_SIGMA_K", 4.0)
    monkeypatch.setattr(settings, "FORECAST_INPUT_PRICE_TOLERANCE", 0.05)
    monkeypatch.setattr(settings, "FORECAST_USE_GARCH_SIGMA", True)
    monkeypatch.setattr(settings, "FORECAST_MC_RANDOM_SEED", 42)
    monkeypatch.setattr(settings, "FORECAST_SKILL_WEIGHTING_ENABLED", False)
    monkeypatch.setattr(settings, "FORECAST_SKILL_WINDOW_DAYS", 365)
    monkeypatch.setattr(settings, "FORECAST_SKILL_MIN_OBS", 30)
    monkeypatch.setattr(settings, "FORECAST_TRACKER_DUE_DATE_LOOKUP_ENABLED", False)
    monkeypatch.setattr(settings, "FORECAST_NAIVE_GATE_ENABLED", False)
    monkeypatch.setattr(settings, "FORECAST_NAIVE_GATE_MIN_IMPROVEMENT", 0.005)
    monkeypatch.setattr(settings, "FORECAST_NAIVE_GATE_MIN_OBS", 60)


def _run(engine: ForecastingEngine, history: pd.Series):
    row = pd.Series({"Symbol": "AAPL", "sector": "Unknown"})
    return engine.generate_forecast(
        row, float(history.iloc[-1]), history_series=history,
        precomputed_garch_term_structure=TERM_STRUCTURE,
    )


def _engine_tf_available_cnn_raises(monkeypatch, tracker, calls: list) -> ForecastingEngine:
    monkeypatch.setattr(forecasting_engine, "TENSORFLOW_AVAILABLE", True)
    engine = ForecastingEngine(tracker=tracker)

    def _boom(*a, **k):
        calls.append((a, k))
        raise AssertionError("run_cnn_lstm_forecast must not be called (archived 2026-12)")

    monkeypatch.setattr(engine, "run_cnn_lstm_forecast", _boom)
    return engine


def _engine_no_tf(monkeypatch, tracker) -> ForecastingEngine:
    monkeypatch.setattr(forecasting_engine, "TENSORFLOW_AVAILABLE", False)
    return ForecastingEngine(tracker=tracker)


def _seed_admits_cnn(db: str, horizon: int = 10, symbol: str = "AAPL") -> None:
    """64 matured non-overlapping outcomes where CNN-LSTM beats naive far
    beyond the gate margin (0.005 vs 0.02)."""
    days = pd.bdate_range(
        end=pd.Timestamp(_today_et()) - pd.offsets.BDay(15), periods=64, freq=pd.offsets.BDay(horizon),
    )
    rows = []
    for i, d in enumerate(days):
        day = pd.Timestamp(d).strftime("%Y-%m-%d")
        ts = f"{day}T15:00:00+00:00"
        sign = 1.0 if i % 2 == 0 else -1.0
        actual = 100.0 * math.exp(sign * 0.02)
        for model, price in (("naive", 100.0), (MODEL_CNN_LSTM, actual * math.exp(sign * 0.005))):
            rows.append((symbol, model, horizon, ts, price, actual, (actual - price) ** 2, ts, day))
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executemany(
            """INSERT INTO forecast_errors
               (symbol, model_name, horizon_days, forecast_ts, forecast_price,
                actual_price, squared_error, recorded_at, forecast_day)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""", rows,
        )


class TestGenerateForecastNeverCallsCnnLstm:
    def test_not_called_succeeds_records_no_cnn_row_and_phase_is_zero(self, tmp_path, monkeypatch):
        tracker = ForecastTracker(db_path=str(tmp_path / "a.db"))
        calls: list = []
        engine = _engine_tf_available_cnn_raises(monkeypatch, tracker, calls)
        out = _run(engine, _price_series())
        assert calls == []
        for h in HORIZONS:
            assert math.isfinite(out[f"Forecast_{h}"]) and out[f"Forecast_{h}"] > 0
        rows = _ledger_rows(tracker._db_path, _today_et())
        assert rows, "the other models are still recorded"
        assert not any(m == MODEL_CNN_LSTM for m, _h in rows), "no fabricated cnn_lstm row"
        assert (MODEL_ARIMA, 10) in rows and (MODEL_MONTE_CARLO, 10) in rows
        assert engine.pop_phase_timings()["seconds"].get("cnn_lstm", 0.0) == 0.0

    def test_no_tracker_also_works(self, monkeypatch):
        calls: list = []
        engine = _engine_tf_available_cnn_raises(monkeypatch, None, calls)
        out = _run(engine, _price_series())
        assert calls == []
        assert all(math.isfinite(out[f"Forecast_{h}"]) for h in HORIZONS)


class TestParityWithTheNoTensorflowPath:
    @pytest.mark.parametrize("seeded_admitting_stats", [False, True])
    def test_published_columns_and_ledger_match_the_no_tf_engine(
        self, tmp_path, monkeypatch, seeded_admitting_stats,
    ):
        history = _price_series(seed=9)
        t_new = ForecastTracker(db_path=str(tmp_path / "new.db"))
        t_ref = ForecastTracker(db_path=str(tmp_path / "ref.db"))
        if seeded_admitting_stats:
            # Old stats that, before the archive, admitted cnn_lstm at h=10.
            _seed_admits_cnn(t_new._db_path)
            _seed_admits_cnn(t_ref._db_path)
        calls: list = []
        new = _run(_engine_tf_available_cnn_raises(monkeypatch, t_new, calls), history)
        ref = _run(_engine_no_tf(monkeypatch, t_ref), history)
        assert calls == []
        assert set(new) == set(ref)
        for key in new:
            assert _same(new[key], ref[key]), key
        for h in HORIZONS:
            assert f"Forecast_{h}_Is_Fallback" in new
        day = _today_et()
        rows_new, rows_ref = _ledger_rows(t_new._db_path, day), _ledger_rows(t_ref._db_path, day)
        assert set(rows_new) == set(rows_ref)
        for k, v in rows_new.items():
            assert all(_same(a, b) for a, b in zip(v, rows_ref[k])), k
        assert not any(m == MODEL_CNN_LSTM for m, _h in rows_new)


class TestGateRejectsRetiredModel:
    def test_retired_set_and_name_still_readable(self):
        assert RETIRED_MODEL_NAMES == frozenset({MODEL_CNN_LSTM})
        assert MODEL_CNN_LSTM in ALL_MODEL_NAMES
        assert GATE_REASON_RETIRED == "retired (archived 2026-12)"

    def test_stats_that_would_admit_cnn_give_retired(self):
        stats = {MODEL_CNN_LSTM: _stats(500, 0.005, 0.02)}
        d = compute_naive_gate(stats, [MODEL_CNN_LSTM], 0.005, 60)
        assert d["rejected"][MODEL_CNN_LSTM] == "retired (archived 2026-12)"
        assert d["admitted"] == [] and d["weights"] == {} and d["fallback_to_naive"] is True

    def test_retired_even_when_it_is_not_a_candidate_this_cycle(self):
        d = compute_naive_gate({MODEL_CNN_LSTM: _stats(500, 0.005, 0.02)}, [], 0.005, 60)
        assert d["rejected"][MODEL_CNN_LSTM] == GATE_REASON_RETIRED

    def test_other_models_weights_still_sum_to_one(self):
        stats = {
            MODEL_CNN_LSTM: _stats(500, 0.001, 0.02),
            MODEL_ARIMA: _stats(500, 0.010, 0.02),
            MODEL_MONTE_CARLO: _stats(500, 0.005, 0.02),
        }
        d = compute_naive_gate(stats, [MODEL_CNN_LSTM, MODEL_ARIMA, MODEL_MONTE_CARLO], 0.005, 60)
        assert d["admitted"] == [MODEL_ARIMA, MODEL_MONTE_CARLO]
        assert MODEL_CNN_LSTM not in d["weights"]
        assert sum(d["weights"].values()) == pytest.approx(1.0)
        assert d["rejected"] == {MODEL_CNN_LSTM: GATE_REASON_RETIRED}
        assert d["fallback_to_naive"] is False
