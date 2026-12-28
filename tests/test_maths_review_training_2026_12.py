"""Maths review 2026-12: two training-input defects.

1. The point-in-time quality factor must equal live scoring's (mean of the
   available profitability measures, no debt fallback).
2. Meta-labeler triple barriers must be mirrored for short events.
"""
from __future__ import annotations

import math
from datetime import datetime

import numpy as np
import pandas as pd
import pytest

import scripts.train_meta_labelers as trainer
from data.historical_store import HistoricalStore
from ml.meta_labeling import build_meta_label_target
from ml.triple_barrier import apply_triple_barrier, get_volatility

_NAN = float("nan")


# ── 1. Quality factor ────────────────────────────────────────────────────────

@pytest.fixture
def store(tmp_path):
    return HistoricalStore(db_path=str(tmp_path / "q.db"))


def _write(store, symbol, typed, raw, report_date="2024-03-31"):
    store.upsert_fundamentals_pit(symbol, typed, raw, report_date=report_date, source="test")


def _quality(store, symbol, when=datetime(2024, 6, 1)):
    return store.get_fundamentals_asof(symbol, when)["quality_factor_score"]


@pytest.mark.parametrize(
    "typed, raw, expected",
    [
        ({"roe": 0.30, "operating_margin": 0.20}, {"grossMargins": 0.70}, 0.40),
        ({"roe": 0.30}, {}, 0.30),
        ({"operating_margin": 0.20}, {}, 0.20),
        ({}, {"grossMargins": 0.70}, 0.70),
        ({"roe": -0.10, "operating_margin": 0.0}, {}, -0.05),
        ({"roe": 0.30, "operating_margin": 0.10}, {"grossMargins": _NAN}, 0.20),
        ({"roe": 0.30, "operating_margin": 0.10}, {"grossMargins": None}, 0.20),
    ],
)
def test_pit_quality_is_mean_of_available_measures(store, typed, raw, expected):
    _write(store, "AAA", typed, raw)
    assert _quality(store, "AAA") == pytest.approx(expected)


def _filing(**concepts):
    def year(value, start="2023-01-01", end="2023-12-31"):
        return [{"start": start, "end": end, "val": value, "filed": "2024-02-15", "form": "10-K", "fp": "FY", "fy": 2023}]
    return {"facts": {"us-gaap": {k: {"units": {"USD": year(*v)}} for k, v in concepts.items()}}}


@pytest.mark.parametrize("extra, expected", [
    ({"GrossProfit": (70.0,)}, 0.70),
    ({"CostOfRevenue": (30.0,)}, 0.70),
    ({"GrossProfit": (65.0,), "CostOfRevenue": (30.0,)}, 0.65),
    ({"GrossProfit": (70.0, "2022-01-01", "2022-12-31")}, None),
    ({}, None),
])
def test_edgar_rows_carry_gross_margin_for_the_same_year(store, extra, expected):
    from data.edgar_fundamentals import compute_pit_ratios

    facts = _filing(Revenues=(100.0,), OperatingIncomeLoss=(20.0,), **extra)
    ratios = compute_pit_ratios(facts, "2024-03-01", 10.0, 100.0)
    if expected is None:
        assert math.isnan(ratios["grossMargins"])
    else:
        assert ratios["grossMargins"] == pytest.approx(expected)
    # The stored row then scores as live scoring would.
    _write(store, "AAA", ratios, ratios)
    assert _quality(store, "AAA") == pytest.approx(0.20 if expected is None else (0.20 + expected) / 2)


def test_backtest_reads_gross_margin_from_the_stored_payload():
    import scripts.refresh_validations as rv

    index = pd.bdate_range("2024-01-01", periods=6)
    raw = pd.Series([None, '{"grossMargins": 0.7}', '{"grossMargins": 0.7}', "{bad", "{}", {"grossMargins": 0.4}], index=index)
    got = rv._gross_margin_from_raw(raw, index)
    np.testing.assert_array_equal(got.to_numpy(), [_NAN, 0.7, 0.7, _NAN, _NAN, 0.4])
    assert rv._gross_margin_from_raw(None, index).isna().all()


def test_pit_quality_has_no_debt_fallback(store):
    _write(store, "AAA", {"debt_to_equity": 1.5}, {})
    assert math.isnan(_quality(store, "AAA"))


def test_batched_pit_rows_match_single_lookup(store):
    from ml.training_data import _PitFundamentalsLookup

    _write(store, "AAA", {"roe": 0.30, "operating_margin": 0.20}, {"grossMargins": 0.70})
    got = _PitFundamentalsLookup(store, "AAA").asof(pd.Timestamp("2024-06-01"))
    assert got["quality_factor_score"] == pytest.approx(0.40)


def test_pit_quality_ignores_rows_after_the_decision_date(store):
    _write(store, "AAA", {"roe": 0.30}, {"grossMargins": 0.50})
    before = _quality(store, "AAA")
    _write(store, "AAA", {"roe": 9.0}, {"grossMargins": 9.0}, report_date="2024-09-30")
    assert _quality(store, "AAA") == before == pytest.approx(0.40)


# ── 2. Meta-labeler barriers for shorts ──────────────────────────────────────

_EVENT = 250


def _close(path_in_sigmas):
    """Alternating +/-1% history, then a path (in sigma units of the event's
    vol) after the event bar, then flat until the vertical barrier is seen."""
    idx = pd.bdate_range("2020-01-01", periods=_EVENT + 40)
    hist = 100.0 * np.cumprod(np.where(np.arange(_EVENT + 1) % 2, 1.01, 1 / 1.01))
    sigma = get_volatility(pd.Series(hist, index=idx[: _EVENT + 1]), span=100).iloc[-1]
    path = list(path_in_sigmas) + [path_in_sigmas[-1]] * (39 - len(path_in_sigmas))
    after = hist[-1] * (1.0 + sigma * np.asarray(path))
    return pd.Series(np.concatenate([hist, after]), index=idx)


def _build(monkeypatch, close, side, events=(_EVENT,)):
    stamps = close.index[list(events)]
    monkeypatch.setattr(trainer, "cusum_filter", lambda *a, **k: stamps)
    primary = pd.Series(side, index=close.index, dtype=float)
    return trainer._events_features_labels_for_symbol(close, primary_signal=primary)


@pytest.mark.parametrize(
    "path, side, wins",
    [
        ([1.5, -3.0], -1, 0),   # stopped at +1 sigma before the fall
        ([0.5, -2.5], -1, 1),   # profit distance reached first
        ([-1.5], -1, 0),        # fell, but short of the 2 sigma target
        ([1.5], -1, 0),         # stopped
        ([0.0], -1, 0),         # timeout
        ([2.5], 1, 1),
        ([-1.5], 1, 0),
        ([0.0], 1, 0),
    ],
)
def test_label_is_one_only_when_the_trade_won_in_its_direction(monkeypatch, path, side, wins):
    X, y_primary, y_barrier, _ = _build(monkeypatch, _close(path), side)
    assert len(X) == 1
    assert build_meta_label_target(y_primary, y_barrier).iloc[0] == wins


def test_short_barrier_label_is_still_the_price_direction(monkeypatch):
    _, _, stopped, _ = _build(monkeypatch, _close([1.5, -3.0]), -1)
    _, _, profit, _ = _build(monkeypatch, _close([0.5, -2.5]), -1)
    assert (stopped.iloc[0], profit.iloc[0]) == (1, -1)


@pytest.mark.parametrize("path", [[1.5, -3.0], [0.5, -2.5], [2.5], [-1.5], [0.0]])
def test_long_labels_are_unchanged(monkeypatch, path):
    close = _close(path)
    _, _, y_barrier, t1 = _build(monkeypatch, close, 1)
    old = apply_triple_barrier(
        close.index[[_EVENT]], close, pt_sl_multiples=(2.0, 1.0),
        vertical_barrier_days=trainer._VERTICAL_BARRIER_DAYS,
    )
    pd.testing.assert_series_equal(y_barrier, old["label"].astype(int), check_exact=True)
    pd.testing.assert_series_equal(t1, pd.to_datetime(old["t1"]), check_exact=True)


def test_mixed_sides_keep_date_order_and_alignment(monkeypatch):
    rng = np.random.default_rng(3)
    idx = pd.bdate_range("2020-01-01", periods=400)
    close = pd.Series(100 * np.exp(np.cumsum(rng.normal(0, 0.01, 400))), index=idx)
    events = list(range(220, 340, 10))
    stamps = idx[events]
    side = pd.Series(1.0, index=idx)
    side.iloc[events[1::2]] = -1.0
    X, yp, yb, t1 = _build(monkeypatch, close, side.to_numpy(), events=events)
    assert list(X.index) == list(stamps) == list(yb.index) == list(yp.index) == list(t1.index)
    for sign, mults in ((1, (2.0, 1.0)), (-1, (1.0, 2.0))):
        ref = apply_triple_barrier(
            yp.index[yp == sign], close, pt_sl_multiples=mults,
            vertical_barrier_days=trainer._VERTICAL_BARRIER_DAYS,
        )
        assert list(yb[yp == sign]) == list(ref["label"])


@pytest.mark.parametrize("path", [[1.5, -3.0], [0.5, -2.5], [0.0]])
def test_short_label_ignores_data_after_its_end(monkeypatch, path):
    close = _close(path)
    _, _, y_barrier, t1 = _build(monkeypatch, close, -1)
    changed = close.copy()
    after = changed.index > t1.iloc[0]
    assert after.any()
    changed[after] *= np.linspace(0.5, 2.0, int(after.sum()))
    _, _, y_barrier2, t12 = _build(monkeypatch, changed, -1)
    assert (y_barrier2.iloc[0], t12.iloc[0]) == (y_barrier.iloc[0], t1.iloc[0])
