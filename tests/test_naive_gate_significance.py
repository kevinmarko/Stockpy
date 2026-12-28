"""Naive forecast gate: the significance test (2026-12)."""
from __future__ import annotations

import math
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from forecasting import forecast_tracker as ft
from forecasting.overlap_robust_test import har_t_test, lower_loss_p_value
from forecasting_engine import ForecastingEngine
from settings import settings


def _stat(p, med=0.01, naive=0.02, n_eff=100):
    out = {"median_abs_log_error": med, "naive_median_abs_log_error": naive, "n_eff": n_eff}
    return out if p == "missing" else {**out, "skill_p": p}


def _gate(stats, **kw):
    return ft.compute_naive_gate(stats, list(stats), 0.005, 60, **kw)


def test_p_value_is_one_sided_and_matches_the_two_sided_test():
    d = np.random.default_rng(1).normal(-0.3, 1.0, 600)
    p = lower_loss_p_value(d, 60)
    assert p < 0.05
    assert p == pytest.approx(har_t_test(d, 60)["p"] / 2)
    assert lower_loss_p_value(-d, 60) == pytest.approx(1 - p)  # a worse model never looks good


def test_short_horizon_uses_the_volatility_dependence_length():
    d = np.random.default_rng(2).normal(-0.1, 1.0, 600)
    assert lower_loss_p_value(d, 10) == lower_loss_p_value(d, 60)
    assert lower_loss_p_value(d, 90) != lower_loss_p_value(d, 60)


@pytest.mark.parametrize("d", [np.zeros(600), np.full(600, np.nan), np.ones(239), []])
def test_untestable_is_none_never_a_number(d):
    assert lower_loss_p_value(d, 10) is None


@pytest.mark.parametrize("p,ok", [(0.05, True), (0.0501, False), (None, False), ("missing", False), (float("nan"), False)])
def test_threshold_and_missing_fail_closed(p, ok):
    d = _gate({"arima": _stat(p)}, max_p_value=0.05)
    assert (d["admitted"] == ["arima"]) is ok
    if not ok:
        assert d["fallback_to_naive"]
        assert d["rejected"]["arima"] == ft.GATE_REASON_NOT_SIGNIFICANT


def test_split_over_eligible_mature_models_only():
    stats = {"arima": _stat(0.02), "prophet": _stat(0.9, med=0.03)}
    assert _gate(stats, max_p_value=0.05)["admitted"] == ["arima"]  # 0.05 / 2, a model failing the margin still counts
    stats["holt_winters"] = _stat(0.9)
    assert _gate(stats, max_p_value=0.05)["admitted"] == []  # 0.05 / 3
    stats["holt_winters"] = _stat(0.9, n_eff=5)  # not mature: not tested
    stats[ft.MODEL_CNN_LSTM] = _stat(0.001)
    stats[ft.MODEL_BLEND] = _stat(0.001)
    assert _gate(stats, max_p_value=0.05)["admitted"] == ["arima"]


def test_one_restores_the_margin_only_rule_and_nan_admits_nothing():
    stats = {"arima": _stat("missing"), "prophet": _stat(0.99, med=0.015)}
    assert _gate(stats, max_p_value=1.0) == _gate(stats)
    assert _gate(stats, max_p_value=1.0)["admitted"] == ["arima", "prophet"]
    assert _gate({"arima": _stat(0.0)}, max_p_value=float("nan"))["admitted"] == []


def test_the_margin_still_applies_to_a_significant_model():
    d = _gate({"arima": _stat(1e-6, med=0.01995)}, max_p_value=0.05)
    assert d["rejected"]["arima"] == ft.GATE_REASON_NOT_BETTER


def test_setting_default_and_bounds():
    assert type(settings).model_fields["FORECAST_NAIVE_GATE_MAX_P_VALUE"].default == 0.05
    for bad in (-0.1, 1.5):
        with pytest.raises(Exception):
            type(settings).__pydantic_validator__.validate_assignment(
                settings.model_copy(), "FORECAST_NAIVE_GATE_MAX_P_VALUE", bad)


def test_engine_reads_the_setting(monkeypatch):
    stats = {"by_horizon": {10: {"arima": _stat(0.2)}}}

    def published():
        gate = ForecastingEngine._read_naive_gate_settings()
        return ForecastingEngine._naive_gated_forecast(stats, 10, {"arima": 110.0}, 100.0, gate)[0]

    monkeypatch.setattr(settings, "FORECAST_NAIVE_GATE_MAX_P_VALUE", 0.05)
    assert published() == 100.0  # naive
    monkeypatch.setattr(settings, "FORECAST_NAIVE_GATE_MAX_P_VALUE", 1.0)
    assert published() == 110.0


AS_OF = datetime(2026, 12, 22, 18, tzinfo=timezone.utc)


@pytest.fixture()
def ledger(tmp_path):
    """620 daily h=10 forecasts: arima has skill, prophet is naive plus noise."""
    db = str(tmp_path / "gate.db")
    ft.ForecastTracker(db_path=db)
    rng = np.random.default_rng(3)
    days = pd.bdate_range(end=pd.Timestamp("2026-12-01"), periods=620)
    r = rng.normal(0, 0.05, len(days))
    rows = []
    for i, day in enumerate(days):
        actual = 100.0 * math.exp(r[i])
        for model, f in ((ft.MODEL_NAIVE, 100.0), (ft.MODEL_ARIMA, 100.0 * math.exp(0.3 * r[i])),
                         ("prophet", 100.0 * math.exp(rng.normal(0, 0.01)))):
            ts = f"{day.date()}T15:00:00+00:00"
            rows.append(("AAPL", model, 10, ts, f, actual, (actual - f) ** 2, ts, str(day.date())))
    order = rng.permutation(len(rows))  # ledger order must not matter
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executemany(
            "INSERT INTO forecast_errors (symbol, model_name, horizon_days, forecast_ts, forecast_price, "
            "actual_price, squared_error, recorded_at, forecast_day) VALUES (?,?,?,?,?,?,?,?,?)",
            [rows[k] for k in order])
    return db


def test_ledger_to_decision_and_both_paths_agree(ledger, monkeypatch):
    t = ft.ForecastTracker(db_path=ledger, readonly=True)
    fast = t.naive_gate_stats("AAPL", [10], 365, AS_OF, min_obs=60)
    monkeypatch.setattr(ft, "_naive_gate_bulk", lambda *a, **k: None)
    slow = t.naive_gate_stats("AAPL", [10], 365, AS_OF, min_obs=60)
    assert fast == slow
    st = fast["by_horizon"][10]
    assert st["arima"]["n_eff"] >= 60
    assert st["arima"]["skill_p"] < 0.001 < 0.05 < st["prophet"]["skill_p"]
    d = ft.compute_naive_gate(st, ["arima", "prophet"], 0.005, 60, max_p_value=0.05)
    assert d["admitted"] == ["arima"]


def test_gate_report_counts_with_and_without_the_test(ledger, monkeypatch):
    from scripts.forecast_skill_report import _gate_lock_line, gate_lock_status

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return AS_OF if tz else AS_OF.replace(tzinfo=None)

    # The symbol list is windowed from the wall clock, not from AS_OF. Reads only:
    # while patched, a real datetime is not an instance of _Frozen.
    monkeypatch.setattr(ft, "datetime", _Frozen)
    monkeypatch.setattr(settings, "FORECAST_NAIVE_GATE_MAX_P_VALUE", 0.0)
    lock = gate_lock_status(ft.ForecastTracker(db_path=ledger, readonly=True), 10, 365, 60, AS_OF)
    assert (lock["symbols_ready"], lock["symbols_qualifying_margin_only"], lock["symbols_qualifying"]) == (1, 1, 0)
    assert "0 publish a model forecast now (1 on the margin alone" in _gate_lock_line(lock, 10)


def test_no_skill_models_rarely_pass_in_simulation():
    """Small version of scripts/naive_gate_null_check.py (2,000 cells: 4.7% vs 81%)."""
    from scripts.naive_gate_null_check import simulate

    margin, test, both = simulate("boundary", 10, "normal", cells=150, models=4, seed=7)
    assert margin > 0.6
    assert test <= 0.10 and both <= test


def test_unmatured_rows_cannot_move_the_p_value(ledger):
    """No lookahead: rewriting outcomes due on or after the as-of day changes nothing."""
    as_of = datetime(2026, 9, 1, 18, tzinfo=timezone.utc)
    t = ft.ForecastTracker(db_path=ledger, readonly=True)
    before = t.naive_gate_stats("AAPL", [10], 365, as_of, min_obs=60)
    with closing(sqlite3.connect(ledger)) as conn, conn:
        n = conn.execute("UPDATE forecast_errors SET actual_price = 500 WHERE forecast_day >= '2026-08-18'").rowcount
    assert n > 0
    after = ft.ForecastTracker(db_path=ledger, readonly=True).naive_gate_stats("AAPL", [10], 365, as_of, min_obs=60)
    assert before == after and before["by_horizon"][10]["arima"]["skill_p"] is not None
