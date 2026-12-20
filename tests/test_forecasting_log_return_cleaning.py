"""Bad closes (zero / negative / trailing NaN) must not silently drop Monte
Carlo or switch the F2 guards off (forecasting_engine.clean_log_returns)."""
from __future__ import annotations

import math
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from forecasting_engine import ForecastingEngine, clean_log_returns
from main_orchestrator import EngineContext
from pipeline.context import RunContext
from pipeline.production_steps import ForecastingStep


def _hist(n=120, seed=3):
    rng = np.random.default_rng(seed)
    px = 100.0 * np.exp(np.cumsum(rng.normal(0.0003, 0.012, n)))
    return pd.Series(px, index=pd.bdate_range("2025-01-01", periods=n))


def _run(history):
    eng = ForecastingEngine()
    eng._tracker = None
    row = pd.Series({"sector": "Technology", "Symbol": "AAPL"})
    last = history[np.isfinite(history) & (history > 0)].iloc[-1]
    out = eng.generate_forecast(row, current_price=float(last), history_series=history)
    return eng, out


def test_helper_drops_inf_nonpositive_nan():
    s = pd.Series([100.0, 101.0, 0.0, 102.0, -5.0, np.nan, 103.0, np.inf, 104.0])
    r = clean_log_returns(s)
    assert len(r) == 4 and np.isfinite(r).all()
    assert r.iloc[0] == pytest.approx(math.log(101.0 / 100.0))
    assert r.iloc[1] == pytest.approx(math.log(102.0 / 101.0))


def test_helper_degenerate_inputs_empty():
    assert clean_log_returns(None).empty
    assert clean_log_returns(pd.Series([5.0])).empty
    assert clean_log_returns(pd.Series([0.0, -1.0])).empty


def test_helper_prefix_unaffected_by_future_mutation():
    h = _hist()
    cut = 80
    base = clean_log_returns(h.iloc[:cut])
    h2 = h.copy()
    h2.iloc[cut:] = np.linspace(1.0, 1e6, len(h) - cut)
    h2.iloc[cut + 3] = 0.0
    again = clean_log_returns(h2.iloc[:cut])
    assert base.to_numpy().tobytes() == again.to_numpy().tobytes()
    assert float(base.mean()) == float(again.mean())
    assert float(base.std()) == float(again.std())


@pytest.mark.parametrize("bad", [0.0, -3.0])
def test_bad_mid_close_keeps_monte_carlo(bad):
    h = _hist()
    h.iloc[60] = bad
    _, out = _run(h)
    assert math.isfinite(out["MC_Target"]) and out["MC_Target"] > 0


def test_trailing_nan_close_keeps_last_close_guard():
    h = _hist()
    h.iloc[-1] = np.nan
    eng, out = _run(h)
    stats = eng.pop_guard_stats()
    assert "no_reference_close" not in stats
    assert math.isfinite(out["MC_Target"]) and out["MC_Target"] > 0


def test_fallback_path_zero_close_gives_finite_mc():
    seen = {}

    class _Boom:
        def generate_forecast(self, *a, **k):
            raise RuntimeError("boom")

        def run_monte_carlo(self, price, mu, sigma, days_forward, **k):
            seen["mu"], seen["sigma"] = mu, sigma
            return price, price * 0.9, price * 1.1

    h = _hist()
    h.iloc[50] = 0.0
    df = pd.DataFrame({"Symbol": ["AAPL"], "Price": [float(h.iloc[-1])]})
    ctx = RunContext(
        force_account=False, started_at=datetime.now(timezone.utc),
        watchlist_file="watchlist.txt", fetch_account_snapshot_fn=lambda *a, **k: None,
        build_macro_dto_fn=lambda: None, get_provider_fn=lambda: None,
        fetch_bars_fn=lambda *a, **k: {}, build_context_extras_fn=lambda *a, **k: {},
        advisory_evaluate_fn=lambda *a, **k: None, symbols=[], dashboard_df=df,
        tech_raw={"AAPL": pd.DataFrame({"Close": h})}, context_extras={},
        engine_context=EngineContext(forecasting_engine=_Boom()),
    )
    ForecastingStep().run(ctx)
    assert "mu" in seen, "fallback never reached run_monte_carlo (history not found)"
    assert math.isfinite(seen["mu"]) and math.isfinite(seen["sigma"])
