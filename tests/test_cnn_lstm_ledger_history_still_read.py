"""tests/test_cnn_lstm_ledger_history_still_read.py

CNN-LSTM archive (PR B, 2026-12): the forecaster is gone, its ledger history is
not. Nothing is deleted from ``forecast_errors``, so every reader of the ledger
must keep working on rows with ``model_name = 'cnn_lstm'`` while nothing writes
new ones:

* pending ``cnn_lstm`` rows are still scored when they come due (the engine's own
  ``update_actuals`` call, made for every symbol it forecasts);
* scored rows are read back by the skill-weight and error views and carry a
  skill weight of their own;
* a blend over the models that are still produced renormalizes over the
  survivors, so its weights sum to 1 even when the ledger weights name
  ``cnn_lstm`` (static and skill paths), and the published ``blend`` row's
  composition never lists it;
* the naive gate keeps ``cnn_lstm`` out ("retired"), so its old stats cannot move
  a published forecast.
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

import forecasting_engine
from forecasting.forecast_tracker import (
    ALL_MODEL_NAMES,
    GATE_REASON_RETIRED,
    MODEL_ARIMA,
    MODEL_BLEND,
    MODEL_CNN_LSTM,
    MODEL_MONTE_CARLO,
    ForecastTracker,
    compute_naive_gate,
)
from forecasting_engine import ForecastingEngine
from settings import settings

HORIZON = 10
TERM_STRUCTURE = {10: 0.30, 30: 0.30, 60: 0.30, 90: 0.30}


def _bdays_ago(n: int) -> datetime:
    et_today = pd.Timestamp.now(tz="America/New_York").normalize()
    return (et_today - pd.offsets.BDay(n) + pd.Timedelta(hours=12)).tz_convert("UTC").to_pydatetime()


def _history(n: int = 260, seed: int = 4) -> pd.Series:
    rng = np.random.RandomState(seed)
    idx = pd.date_range("2024-01-01", periods=n, freq="B")
    return pd.Series(50.0 * np.exp(np.cumsum(rng.normal(0.0003, 0.015, n))), index=idx, name="Close")


@pytest.fixture(autouse=True)
def _deterministic(monkeypatch):
    monkeypatch.setattr(forecasting_engine, "PROPHET_AVAILABLE", False)
    monkeypatch.setattr(settings, "FORECAST_MC_RANDOM_SEED", 42)
    monkeypatch.setattr(settings, "FORECAST_SKILL_MIN_OBS", 30)
    monkeypatch.setattr(settings, "FORECAST_SKILL_WINDOW_DAYS", 365)
    monkeypatch.setattr(settings, "FORECAST_TRACKER_DUE_DATE_LOOKUP_ENABLED", False)
    monkeypatch.setattr(settings, "FORECAST_NAIVE_GATE_ENABLED", False)
    monkeypatch.setattr(settings, "FORECAST_CLAMP_SIGMA_K", 4.0)
    monkeypatch.setattr(settings, "FORECAST_USE_GARCH_SIGMA", True)


@pytest.fixture
def tracker(tmp_path) -> ForecastTracker:
    return ForecastTracker(db_path=str(tmp_path / "ledger.db"))


def _score_history(tracker: ForecastTracker, symbol: str = "AAPL", n: int = 35) -> None:
    """``n`` non-overlapping h=10 outcomes for arima, monte_carlo AND cnn_lstm,
    recorded and scored through the tracker's own API (the rows the live ledger
    already holds from before the archive)."""
    for i in range(n):
        ts = _bdays_ago(HORIZON + 2 + i * HORIZON)
        tracker.record_forecasts(symbol, HORIZON, {
            MODEL_ARIMA: 100.0, MODEL_MONTE_CARLO: 101.0, MODEL_CNN_LSTM: 104.0,
        }, ts)
        tracker.update_actuals(symbol, HORIZON, 100.0, datetime.now(timezone.utc))


def _model_rows(db: str, model: str) -> list:
    with closing(sqlite3.connect(db)) as conn, conn:
        return conn.execute(
            "SELECT actual_price, squared_error FROM forecast_errors WHERE model_name = ?", (model,),
        ).fetchall()


class TestHistoricalRowsAreStillScoredAndRead:
    def test_the_model_name_is_still_registered(self):
        assert MODEL_CNN_LSTM in ALL_MODEL_NAMES

    def test_history_is_scored_and_listed_in_the_error_view(self, tracker):
        _score_history(tracker)
        rows = _model_rows(tracker._db_path, MODEL_CNN_LSTM)
        assert len(rows) == 35 and all(actual is not None and se is not None for actual, se in rows)
        by_model = {r["model_name"]: r for r in tracker.get_error_by_model("AAPL", HORIZON, window_days=2000)}
        assert MODEL_CNN_LSTM in by_model
        assert by_model[MODEL_CNN_LSTM]["rmse"] == pytest.approx(4.0)
        assert by_model[MODEL_ARIMA]["rmse"] == pytest.approx(0.0, abs=1e-9)

    def test_skill_weights_still_name_cnn_lstm_and_sum_to_one(self, tracker):
        _score_history(tracker)
        weights = tracker.get_skill_weights("AAPL", HORIZON, window_days=365, min_obs=30)
        assert MODEL_CNN_LSTM in weights
        assert sum(weights.values()) == pytest.approx(1.0)

    def test_a_pending_cnn_lstm_row_is_scored_when_due(self, tracker):
        """The engine calls ``update_actuals`` for the symbol it forecasts, which
        scores every pending row of every model, a cnn_lstm row written before the
        archive included."""
        ts = _bdays_ago(HORIZON + 3)
        assert tracker.record_forecasts("AAPL", HORIZON, {MODEL_CNN_LSTM: 104.0, MODEL_ARIMA: 100.0}, ts)
        assert tracker.pending_count("AAPL", HORIZON) == 2
        history = _history()
        row = pd.Series({"Symbol": "AAPL", "sector": "Unknown"})
        ForecastingEngine(tracker=tracker).generate_forecast(
            row, float(history.iloc[-1]), history_series=history,
            precomputed_garch_term_structure=TERM_STRUCTURE,
        )
        scored = _model_rows(tracker._db_path, MODEL_CNN_LSTM)
        assert len(scored) == 1 and scored[0][0] is not None, "the old pending cnn_lstm row was not scored"


class TestBlendsOverTheRemainingModelsSumToOne:
    P = 50.0

    @pytest.mark.parametrize("weights", [
        {},
        {MODEL_ARIMA: 0.25, MODEL_MONTE_CARLO: 0.25, MODEL_CNN_LSTM: 0.5},
        {MODEL_ARIMA: 0.1, MODEL_MONTE_CARLO: 0.2, MODEL_CNN_LSTM: 0.7},
    ])
    def test_equal_prices_blend_to_that_price_and_composition_omits_cnn(self, weights):
        price, comp = ForecastingEngine._blend_with_skill_detail(
            {MODEL_ARIMA: self.P, MODEL_MONTE_CARLO: self.P}, weights, "MC", 99.0,
        )
        assert price == pytest.approx(self.P, rel=1e-12)
        assert comp and MODEL_CNN_LSTM not in comp

    def test_ledger_weights_that_name_cnn_lstm_renormalize_over_the_survivors(self, tracker):
        _score_history(tracker)
        weights = tracker.get_skill_weights("AAPL", HORIZON, window_days=365, min_obs=30)
        assert MODEL_CNN_LSTM in weights
        forecasts = {MODEL_ARIMA: 10.0, MODEL_MONTE_CARLO: 20.0}
        survivors = {m: w for m, w in weights.items() if m in forecasts}
        total = sum(survivors.values())
        price, comp = ForecastingEngine._blend_with_skill_detail(forecasts, weights, "MC", 99.0)
        assert price == pytest.approx(sum(forecasts[m] * w / total for m, w in survivors.items()))
        assert MODEL_CNN_LSTM not in comp

    def test_a_published_blend_row_never_lists_cnn_lstm(self, tracker, monkeypatch):
        monkeypatch.setattr(settings, "FORECAST_SKILL_WEIGHTING_ENABLED", True)
        _score_history(tracker)
        history = _history()
        row = pd.Series({"Symbol": "AAPL", "sector": "Unknown"})
        engine = ForecastingEngine(tracker=tracker)
        out = engine.generate_forecast(
            row, float(history.iloc[-1]), history_series=history,
            precomputed_garch_term_structure=TERM_STRUCTURE,
        )
        assert out["Forecast_10_Is_Fallback"] is False
        day = pd.Timestamp.now(tz="America/New_York").strftime("%Y-%m-%d")
        with closing(sqlite3.connect(tracker._db_path)) as conn, conn:
            comps = [bm for (bm,) in conn.execute(
                "SELECT blend_models FROM forecast_errors WHERE model_name = ? AND forecast_day = ?",
                (MODEL_BLEND, day),
            ).fetchall()]
            new_cnn = conn.execute(
                "SELECT COUNT(*) FROM forecast_errors WHERE model_name = ? AND forecast_day = ?",
                (MODEL_CNN_LSTM, day),
            ).fetchone()[0]
        assert comps and all(MODEL_CNN_LSTM not in (c or "").split(",") for c in comps)
        assert new_cnn == 0, "no new cnn_lstm row is written after the archive"


class TestGateKeepsOldStatsFromAdmittingIt:
    def test_old_stats_that_would_admit_it_give_retired(self):
        stats = {MODEL_CNN_LSTM: {"n": 500, "n_eff": 500, "median_abs_log_error": 0.001,
                                  "naive_median_abs_log_error": 0.02}}
        decision = compute_naive_gate(stats, [MODEL_CNN_LSTM], 0.005, 60)
        assert decision["rejected"][MODEL_CNN_LSTM] == GATE_REASON_RETIRED
        assert decision["admitted"] == []
