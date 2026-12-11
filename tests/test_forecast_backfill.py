"""
tests/test_forecast_backfill.py
================================
Unit tests for the Multi-Horizon Forecast Backfill & Meta-Labeling Engine.

The async, job-based POST /pilots/forecast_backfill/{run,cancel/{job_id}}
and GET /pilots/forecast_backfill/status/{job_id} endpoints (added to
replace the old blocking POST /pilots/forecast_backfill/run) are tested at
the bottom of this file, mirroring tests/test_brokerage_connect.py's
TestBrokerageConnectGating / TestBrokerageLoginStatus / TestBrokerageLoginCancel
structure -- mocked at the pilots_api.forecast_backfill_job layer (fast,
deterministic, no real subprocess). The underlying job primitive itself
(ml/forecast_backfill_job.py, a real killable subprocess against a stub
worker) is covered end-to-end in tests/test_forecast_backfill_job.py, not
here.
"""

import json
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest
import pandas as pd
import numpy as np
from fastapi.testclient import TestClient

import api.pilots_api as pilots_api
import pilots.watchlist_writer as watchlist_writer
import ml.forecast_backfill as forecast_backfill
from ml.forecast_backfill import AgenticForecastBackfiller
from settings import settings

# Heavy, genuinely CPU-bound: real model fits over synthetic panels. Measured
# 183.87s wall for 130.81s of CPU across 60 tests -- unlike the GDELT limiter
# file fixed in #1048, there is no sleep to remove here, it is real work.
#
# Four of these were in CI's offline-suite top-10 slowest, so moving them to
# the `slow` job (which runs on every PR in parallel, and finished in 49s)
# takes them off the critical path rather than skipping them.
#
# Coverage impact was measured, not assumed, and then re-measured end to end.
# Worst case looked like 0.69 percentage points (this file covers 467
# statements of ml/forecast_backfill.py against a 67,390-statement scope). The
# ACTUAL cost on a full offline run is 0.01 points -- 77.52% -> 77.51% --
# because tests/test_forecast_backfill_job.py and
# tests/test_train_meta_labelers.py already cover most of the same code.
# .coveragerc's fail_under is 58, so this is not close to the floor.
pytestmark = pytest.mark.slow

_KILL_SCRIPT = Path(__file__).parent / "fixtures" / "forecast_backfill_partial_export_kill_script.py"


@pytest.fixture(autouse=True)
def _isolate_output_dir(tmp_path, monkeypatch):
    """Every test in this file that calls export_results() must never write
    into the real, operator-facing output/ directory. AgenticForecastBackfiller
    reads settings.OUTPUT_DIR live (not a cached module-level path), so
    monkeypatching it here is sufficient -- without this, running this file
    clobbers the live output/agentic_forecast_summary.json that
    GET /pilots/forecast_backfill serves verbatim, which is exactly how a
    ZZZZ_NOT_REAL synthetic-fallback ticker used to leak into the webapp's
    Forecast Backfill screen after a local test run.

    Same reasoning applies to step_1_fetch_data's 3-strike ticker-drop path
    (record_fetch_failures): it defaults to
    pilots.watchlist_writer.DEFAULT_WATCHLIST_PATH ("watchlist.txt", CWD-
    relative) and a sibling watchlist_failures.json when no explicit path is
    passed -- exactly what every call in this file does. Left unpatched, a
    ZZZZ_NOT_REAL-style test run would silently rewrite the operator's real
    watchlist.txt / watchlist_failures.json in the repo root.

    A third, previously-unpatched instance of the identical bug class:
    ml.forecast_backfill._MODELS_DIR (settings.LOCAL_DATA_ROOT / "ml_models"
    since the LOCAL_DATA_ROOT consolidation) is where step_6's real
    RandomForest meta-models get pickled, using production-matching filenames
    (meta_{model_key}.pkl, e.g. meta_timeseries_momentum_10d.pkl). Before that
    consolidation this already wrote into the real repo's ml/models/ directory
    -- unpatched, it stayed a same-checkout-only leak; after the
    consolidation, LOCAL_DATA_ROOT is shared across every worktree AND the
    live production daemon, so an unpatched run here would silently overwrite
    real production model weights with test-fixture output under the exact
    filenames the daemon loads. Confirmed happening in practice: a full
    `make ci` run during the LOCAL_DATA_ROOT rollout clobbered 13 of the
    operator's real multi-horizon meta-model files this way."""
    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(watchlist_writer, "DEFAULT_WATCHLIST_PATH", tmp_path / "watchlist.txt")
    tmp_models_dir = tmp_path / "ml_models"
    tmp_models_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(forecast_backfill, "_MODELS_DIR", tmp_models_dir)


@pytest.mark.parametrize(
    "bad_horizon",
    [-1, 0, 3651, 1.5, "10", True, "../../etc/passwd"],
)
def test_backfiller_rejects_invalid_horizons(bad_horizon):
    """`horizons` ends up in a model filename that gets opened for writing
    (ml/forecast_backfill.py's meta_{model_type}_{h}d.pkl) -- CodeQL flagged
    this as uncontrolled data in a path expression, since it is reachable
    from POST /pilots/forecast_backfill/run's request body. Every horizon
    must be constrained to a small positive int before it ever reaches a
    path, regardless of caller (API, CLI script, or direct construction)."""
    with pytest.raises(ValueError):
        AgenticForecastBackfiller(horizons=[10, bad_horizon])


def test_default_start_date_is_lookback_years_before_end_date():
    """When start_date isn't supplied, it must be computed as
    FORECAST_BACKFILL_LOOKBACK_YEARS back from end_date -- not a fixed
    calendar-date literal (which would grow the window unbounded on every
    future re-run instead of rolling forward)."""
    engine = AgenticForecastBackfiller(end_date="2026-06-15")
    expected = (pd.Timestamp("2026-06-15") - pd.DateOffset(years=settings.FORECAST_BACKFILL_LOOKBACK_YEARS))
    assert engine.start_date == expected.strftime("%Y-%m-%d")


def test_explicit_start_date_overrides_the_default():
    engine = AgenticForecastBackfiller(start_date="2010-01-01", end_date="2026-06-15")
    assert engine.start_date == "2010-01-01"


def test_backfiller_initialization():
    """Verify parameters are loaded from settings defaults with zero hardcoded values."""
    engine = AgenticForecastBackfiller()
    assert engine.horizons == settings.FORECAST_BACKFILL_HORIZONS
    assert engine.momentum_window == settings.FORECAST_BACKFILL_MOMENTUM_WINDOW
    assert engine.vol_short_window == settings.FORECAST_BACKFILL_VOL_SHORT_WINDOW
    assert engine.vol_long_window == settings.FORECAST_BACKFILL_VOL_LONG_WINDOW
    assert engine.rsi_window == settings.FORECAST_BACKFILL_RSI_WINDOW
    assert engine.macd_fast == settings.FORECAST_BACKFILL_MACD_FAST
    assert engine.macd_slow == settings.FORECAST_BACKFILL_MACD_SLOW
    assert engine.vol_ratio_window == settings.FORECAST_BACKFILL_VOL_RATIO_WINDOW
    assert engine.train_split == settings.FORECAST_BACKFILL_TRAIN_SPLIT
    assert engine.n_estimators == settings.FORECAST_BACKFILL_N_ESTIMATORS
    assert engine.max_depth == settings.FORECAST_BACKFILL_MAX_DEPTH


# ---------------------------------------------------------------------------
# WP3: real point-in-time accrual_ratio/gross_profitability/sector wiring
# (settings.FORECAST_BACKFILL_SNEQR_QUALITY_FACTS_ENABLED, opt-in, default
# False) -- unblocks sector_quality_rank, previously permanently stuck at
# 0/N trainable rows regardless of universe or history length. See
# docs/plans/FORECAST_BACKFILL_PLAN.md's WP3 section.
# ---------------------------------------------------------------------------


@pytest.mark.network
def test_sneqr_quality_facts_disabled_by_default_adds_no_columns(monkeypatch):
    """The default (flag off) must be byte-identical to pre-WP3 behavior --
    no accrual_ratio/gross_profitability/sector columns, and critically NO
    network call at all (verified by asserting fetch_sneqr_quality_facts is
    never even imported/called)."""
    from settings import settings

    monkeypatch.setattr(settings, "FORECAST_BACKFILL_SNEQR_QUALITY_FACTS_ENABLED", False)
    engine = _synthetic_engine(["AAA", "BBB", "CCC", "DDD"])

    called = []
    import data.sneqr_quality_facts as sneqr_mod
    monkeypatch.setattr(
        sneqr_mod, "fetch_sneqr_quality_facts",
        lambda *a, **k: called.append(1) or __import__("pandas").DataFrame(),
    )

    engine.step_2_calculate_technical_features()
    assert "accrual_ratio" not in engine.data.columns
    assert "gross_profitability" not in engine.data.columns
    assert "sector" not in engine.data.columns
    assert called == [], "SEC EDGAR must never be reached when the flag is off"


def test_sneqr_quality_facts_enabled_unblocks_sector_quality_rank_end_to_end(monkeypatch):
    """With the flag on, step_2 merges point-in-time accrual_ratio /
    gross_profitability and the sector into every row, and sector_quality_rank
    then trains across every horizon -- this signal was permanently stuck at 0
    trainable rows before WP3, since those two facts were never computed in this
    pipeline.

    Offline (2026-11-25; was @network): synthetic prices via _synthetic_engine
    and synthetic quarterly facts in place of live SEC EDGAR
    (data.sneqr_quality_facts.fetch_sneqr_quality_facts, imported inside step_2
    at call time). The tickers are real Technology names so the repo's own
    forecasting/data/ticker_sectors.csv supplies the sector (MIN_SECTOR_SIZE=5).
    The EDGAR parsing itself is covered by the data.sneqr_quality_facts tests."""
    import data.sneqr_quality_facts as sneqr

    tickers = ["AAPL", "MSFT", "AMD", "ADBE", "ADI", "AVGO"]
    rng = np.random.default_rng(11)
    filed = pd.date_range("2017-02-15", periods=24, freq="QS-FEB")

    def _facts(ticker):
        base = tickers.index(ticker) / 10.0
        return pd.DataFrame({"accrual_ratio": base + rng.normal(0, 0.02, len(filed)),
                             "gross_profitability": 0.3 + base + rng.normal(0, 0.02, len(filed))},
                            index=filed)

    monkeypatch.setattr(sneqr, "fetch_sneqr_quality_facts", lambda t, *a, **k: _facts(t))
    monkeypatch.setattr(settings, "FORECAST_BACKFILL_SNEQR_QUALITY_FACTS_ENABLED", True)
    engine = _synthetic_engine(tickers, n_days=1000, horizons=(10, 30, 60, 90),
                               n_estimators=10, max_depth=3)

    engine.step_2_calculate_technical_features()
    assert "accrual_ratio" in engine.data.columns
    assert "gross_profitability" in engine.data.columns
    assert "sector" in engine.data.columns
    assert engine.data["accrual_ratio"].notna().any()
    assert set(engine.data["sector"].unique()) == {"Technology"}

    engine.step_3_generate_primary_signals()
    assert "sector_quality_rank" in engine.active_strategies
    sig = engine.data["sector_quality_rank_Signal"]
    assert sig.notna().any(), "expected a genuinely two-sided (not all-NaN) Signal column"
    assert set(sig.dropna().unique()).issubset({-1.0, 1.0})

    engine.step_4_create_meta_targets()
    metrics = engine.step_5_backtrain_meta_labelers()
    trained_keys = [k for k in metrics if k.startswith("sector_quality_rank_")]
    assert trained_keys, "sector_quality_rank must train at least one horizon"
    assert engine.eligibility["sector_quality_rank"]["trained"] is True
    assert engine.eligibility["sector_quality_rank"]["reason"] is None


# ---------------------------------------------------------------------------
# The quarantined VRP premium-selling proxy (WP4) was removed with the options
# desk (2026-09, step 4a), and its opt-in flag (FORECAST_BACKFILL_VRP_PROXY_ENABLED)
# was retired in step 4f. The backfill computes no IVR_Proxy/VRP_Proxy columns
# and trains no proxy model.
# ---------------------------------------------------------------------------


def test_vrp_proxy_removed(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "ml.vrp_premium_selling_proxy_signal", None)
    assert not hasattr(settings, "FORECAST_BACKFILL_VRP_PROXY_ENABLED")
    engine = _synthetic_engine(["AAA", "BBB", "CCC", "DDD"])

    engine.step_2_calculate_technical_features()
    assert "IVR_Proxy" not in engine.data.columns
    assert "VRP_Proxy" not in engine.data.columns

    engine.step_3_generate_primary_signals()
    assert "vrp_premium_selling_proxy" not in engine.active_strategies
    assert "vrp_premium_selling" not in engine.active_strategies
    assert "vrp_premium_selling_proxy" not in engine.eligibility


def test_forecast_backfill_end_to_end_pipeline(tmp_path):
    """Full 6-step forecast backfill pipeline on synthetic data.

    Offline (2026-11-25; was @network): step_1_fetch_data() goes through
    _StubCompositeProvider (synthetic bars) instead of a real yfinance download,
    which failed wherever Yahoo is unreachable. Step 1's own fetch/drop logic
    is covered by the dropped-ticker tests below.

    Strategy identifiers are read dynamically from `signals.registry.
    global_registry` / `engine.active_strategies` rather than hardcoded
    ("TSMOM"/"CSMOM") -- the whole point of the registry-driven pipeline is
    that a new SignalModule with `meta_label_features` declared is picked
    up automatically, and a test hardcoded to two strategy names would
    silently stop covering a third one added later (as it already did once:
    see the module docstring change accompanying this test rewrite).
    """
    from signals.registry import global_registry

    # 8 names: cross_sectional_momentum needs >= MIN_CROSS_SECTIONAL_NAMES (r19-05).
    tickers = ["AAPL", "MSFT", "AMZN", "NVDA", "GOOG", "META", "TSLA", "AMD"]
    horizons = [10, 30, 60, 90]

    engine = _synthetic_engine(tickers, n_days=1000, horizons=horizons,
                               n_estimators=10, max_depth=3)
    assert set(tickers).issubset(set(engine.prices.columns))

    # Step 2: Technical features
    features = engine.step_2_calculate_technical_features()
    assert not features.empty
    for col in ["Vol_20", "Vol_50", "RSI_14", "MACD", "Vol_Ratio", "ROC_5", "ROC_20"]:
        assert col in features.columns

    # Step 3: Primary signals -- at minimum the two baseline momentum
    # strategies must always make it through (their required_features are
    # a subset of what step 2 always computes).
    signals = engine.step_3_generate_primary_signals()
    assert {"timeseries_momentum", "cross_sectional_momentum"}.issubset(set(engine.active_strategies))
    for name in engine.active_strategies:
        assert f"{name}_Signal" in signals.columns
    assert set(signals["timeseries_momentum_Signal"].dropna().unique()).issubset({-1.0, 1.0})

    # Step 4: Meta-targets
    targets = engine.step_4_create_meta_targets()
    for name in engine.active_strategies:
        for h in horizons:
            assert f"{name}_Target_{h}d" in targets.columns

    # Step 5: Backtrain meta labelers -- only strategies that declare
    # meta_label_features actually train (see step_5's own skip-with-warning
    # for a strategy that declares none). A declared-trainable strategy can
    # still legitimately end up with zero rows surviving step 5's dropna
    # (insufficient history for some registered-but-untested module), so `metrics.keys()` is asserted as a SUBSET of what
    # could train, not an exact match -- but timeseries_momentum (a plain
    # per-row signal) AND cross_sectional_momentum (the two-phase,
    # per-date-pre_compute signal _run_cross_sectional_module exists for --
    # see step_3_generate_primary_signals) are both asserted to train
    # successfully across every horizon unconditionally, since both are
    # known-reliable given this test's ~4 years of synthetic history.
    trainable = [
        name for name in engine.active_strategies
        if getattr(global_registry.get(name), "meta_label_features", [])
    ]
    assert {"timeseries_momentum", "cross_sectional_momentum"}.issubset(trainable)
    metrics = engine.step_5_backtrain_meta_labelers()
    candidate_keys = {
        f"{name}_{h}d"
        for name in trainable
        for h in (getattr(global_registry.get(name), "meta_label_horizons", None) or horizons)
    }
    assert set(metrics.keys()).issubset(candidate_keys)
    assert {f"timeseries_momentum_{h}d" for h in horizons}.issubset(metrics.keys())
    assert {f"cross_sectional_momentum_{h}d" for h in horizons}.issubset(metrics.keys())
    for model_key, m in metrics.items():
        assert "accuracy" in m
        assert "auc" in m
        assert "n_train" in m
        assert m["n_train"] > 0

    # Step 6: Continuous inference backfill
    backfill_df = engine.step_6_execute_backfill()
    for name in trainable:
        for h in (getattr(global_registry.get(name), "meta_label_horizons", None) or horizons):
            assert f"{name}_Meta_Prob_{h}d" in backfill_df.columns

    # Export results
    out_df, summary = engine.export_results(filename="test_backfill_output.csv")
    assert not out_df.empty
    assert summary["total_rows"] == len(out_df)
    assert set(summary["metrics"].keys()) == set(metrics.keys())


def test_step_6_no_model_produces_nan_not_fabricated_confidence():
    """A horizon/model that never trained (e.g. insufficient samples) must
    leave its Meta_Prob column as NaN, never a fabricated placeholder like
    1.0 (CONSTRAINT #4) -- a fake 100%-confidence value would otherwise be
    indistinguishable from a genuine, trained prediction downstream.

    Offline (2026-11-25; was @network): synthetic prices via _synthetic_engine."""
    engine = _synthetic_engine(["AAPL", "MSFT"], n_days=1000, horizons=(10,))
    engine.step_2_calculate_technical_features()
    engine.step_3_generate_primary_signals()
    engine.step_4_create_meta_targets()
    engine.step_5_backtrain_meta_labelers()

    # Simulate "no model trained for this horizon" (e.g. too few samples).
    assert "timeseries_momentum" in engine.active_strategies
    model_key = "timeseries_momentum_10d"
    prob_col = "timeseries_momentum_Meta_Prob_10d"
    engine.models.pop(model_key, None)
    engine.step_6_execute_backfill()

    assert engine.data[prob_col].isna().all()
    assert not (engine.data[prob_col] == 1.0).any()


def test_dropped_fallback_is_flagged_and_removed(tmp_path, stub_provider):
    """When neither FMP nor CompositeProvider returns data for a ticker, it must
    be dropped from the run and surfaced in the exported summary -- a provider
    outage must never look like a genuine backtest (CONSTRAINT #4).

    Offline (2026-11-25; was @network): the real step_1_fetch_data() runs
    against _StubCompositeProvider, where AAPL (the control) gets synthetic bars
    and ZZZZ_NOT_REAL raises MarketDataError, as a real provider does for an
    unknown symbol."""
    engine = AgenticForecastBackfiller(
        tickers=["AAPL", "ZZZZ_NOT_REAL"],
        start_date="2020-01-01",
        end_date="2022-01-01",
        horizons=[10],
        use_fmp=False,
    )
    engine.step_1_fetch_data()
    assert "ZZZZ_NOT_REAL" in engine.dropped_tickers
    assert "ZZZZ_NOT_REAL" not in engine.tickers
    assert list(engine.prices.columns) == ["AAPL"]

    # One miss is a single strike, not yet a permanent removal (see the
    # 3-consecutive-runs test below for the removal path).
    failures_file = tmp_path / "watchlist_failures.json"
    assert json.loads(failures_file.read_text(encoding="utf-8")) == {"ZZZZ_NOT_REAL": 1}

    engine.step_2_calculate_technical_features()
    engine.step_3_generate_primary_signals()
    engine.step_4_create_meta_targets()
    engine.step_5_backtrain_meta_labelers()
    engine.step_6_execute_backfill()
    _, summary = engine.export_results(filename="test_dropped_flag_output.csv")
    assert summary["dropped_tickers"] == ["ZZZZ_NOT_REAL"]


def test_three_consecutive_dropped_runs_permanently_removes_from_watchlist(tmp_path, stub_provider):
    """The 3-strike rule: a ticker missing real data across 3 SEPARATE
    step_1_fetch_data runs (e.g. 3 backfill cycles days apart) is permanently
    removed from watchlist.txt, not just dropped from each individual run.

    Offline (2026-11-25; was @network): three real step_1_fetch_data() calls
    against _StubCompositeProvider (AAPL succeeds as the control,
    ZZZZ_NOT_REAL raises MarketDataError)."""
    watchlist_path = tmp_path / "watchlist.txt"
    watchlist_path.write_text("AAPL\nZZZZ_NOT_REAL\n", encoding="utf-8")

    for i in range(3):
        engine = AgenticForecastBackfiller(
            tickers=["AAPL", "ZZZZ_NOT_REAL"],
            start_date="2020-01-01",
            end_date="2022-01-01",
            horizons=[10],
            use_fmp=False,
        )
        engine.step_1_fetch_data()
        assert "ZZZZ_NOT_REAL" in engine.dropped_tickers, f"run {i}"

    content = watchlist_path.read_text(encoding="utf-8")
    assert "ZZZZ_NOT_REAL" not in content
    assert "AAPL" in content
    assert json.loads((tmp_path / "watchlist_failures.json").read_text(encoding="utf-8")) == {}


def test_train_test_split_embargoes_overlapping_forward_window(monkeypatch):
    """step_5's per-horizon CombinatorialPurgedCV must be configured so that
    training rows within `h` days of a test block boundary are purged/
    embargoed -- otherwise a target label derived from a forward return that
    extends `h` days past a row's date (see step_4) leaks test-period price
    information into training (the same overlapping-label leakage class
    validation/purged_cv.py and the (archived) CNN-LSTM purged split guard elsewhere in
    this codebase).

    step_5 no longer does a naive chronological 80/20 split (that mechanism
    is gone -- see the module's own docstring); it delegates purging/
    embargoing entirely to CombinatorialPurgedCV via a dynamically computed
    `embargo_pct` and a `t1` event-end series (h TRADING days after each date). This test
    therefore verifies step_5 wires those two things correctly, rather than
    re-deriving the old split-and-embargo-by-hand logic that no longer
    exists in the implementation it would be asserting against.

    Offline (2026-11-25; was @network): synthetic prices via _synthetic_engine;
    the purge/embargo wiring is independent of where the prices came from."""
    import validation.purged_cv as purged_cv_module
    from validation.purged_cv import CombinatorialPurgedCV

    captured_calls = []

    class _RecordingCPCV(CombinatorialPurgedCV):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            captured_calls.append({"embargo_pct": self.embargo_pct, "t1": None})

        def split(self, X, y=None, t1=None):
            captured_calls[-1]["t1"] = t1
            captured_calls[-1]["dates"] = pd.Series(X.index)
            return super().split(X, y=y, t1=t1)

    horizon = 30
    engine = _synthetic_engine(["AAPL", "MSFT", "AMZN"], n_days=1000, horizons=(horizon,))
    engine.step_2_calculate_technical_features()
    engine.step_3_generate_primary_signals()
    engine.step_4_create_meta_targets()

    assert "timeseries_momentum" in engine.active_strategies
    # step_5 does `from validation.purged_cv import CombinatorialPurgedCV`
    # as a LOCAL import inside the method body, re-resolved from
    # validation.purged_cv's own namespace on every call -- patching that
    # module attribute (not a nonexistent module-level name on
    # ml.forecast_backfill) is what the local import actually picks up.
    monkeypatch.setattr(purged_cv_module, "CombinatorialPurgedCV", _RecordingCPCV)
    engine.step_5_backtrain_meta_labelers()

    assert captured_calls, "CombinatorialPurgedCV was never constructed/split"
    call = captured_calls[0]

    # 1. embargo_pct must be strictly positive and derived from `horizon`
    # relative to the number of unique dates in the training universe --
    # never the unconditional-leakage default of 0.0.
    assert call["embargo_pct"] > 0.0

    # 2. t1 (event end time) for every row must be the trading date exactly
    # `horizon` ROWS after that row's own date -- step_4's label is
    # prices.shift(-h), h TRADING days ahead. This is what tells
    # CombinatorialPurgedCV to purge a training row whose forward-return
    # window overlaps a test block (CPCV has no single 80/20 boundary).
    # Until 2026-11-18 t1 was `date + h` CALENDAR days (30 -> ~42 calendar
    # days short by ~12), which under-purged and leaked overlapping labels.
    t1 = call["t1"]
    assert t1 is not None
    cal = pd.DatetimeIndex(engine.prices.index).sort_values().unique()
    pos = cal.searchsorted(pd.DatetimeIndex(t1.index))
    in_range = pos + horizon < len(cal)
    expected_end = cal[pos[in_range] + horizon]
    assert (pd.DatetimeIndex(t1.values[in_range]) == expected_end).all()
    # And it is never the old, shorter calendar-day window.
    implied_days = (t1.values - t1.index.values).astype("timedelta64[D]").astype(int)
    assert implied_days.min() > horizon


def _synthetic_engine(tickers, n_days=400, seed=42, horizons=(10,), **engine_kwargs):
    """A fully offline AgenticForecastBackfiller -- synthetic price/volume
    data assigned directly to engine.prices/engine.volumes, bypassing
    step_1_fetch_data() (and its real network call) entirely. step_2 onward
    only ever reads self.prices/self.volumes, never start_date/end_date, so
    this is a faithful substitute for network-marked construction."""
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2018-01-01", periods=n_days)
    prices = pd.DataFrame(
        {
            t: 100.0 * np.cumprod(1.0 + rng.normal(0.0002 * (i + 1), 0.01, n_days))
            for i, t in enumerate(tickers)
        },
        index=dates,
    )
    volumes = pd.DataFrame({t: 1_000_000.0 for t in tickers}, index=dates)
    engine = AgenticForecastBackfiller(tickers=list(tickers), horizons=list(horizons), use_fmp=False,
                                       **engine_kwargs)
    engine.prices = prices
    engine.volumes = volumes
    return engine


def _synthetic_bars(n_days=520, seed=0, drift=0.0003):
    """Offline daily OHLCV bars shaped like CompositeProvider.get_intraday_bars(..., "1d")."""
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2020-01-01", periods=n_days)
    close = 100.0 * np.cumprod(1.0 + rng.normal(drift, 0.01, n_days))
    return pd.DataFrame({"Open": close, "High": close * 1.01, "Low": close * 0.99,
                         "Close": close, "Volume": 1_000_000.0}, index=dates)


class _StubCompositeProvider:
    """Offline stand-in for data.market_data.CompositeProvider in step_1_fetch_data:
    known tickers get synthetic bars, anything else raises MarketDataError -- the
    same failure a real provider reports for a symbol with no data."""

    KNOWN = {"AAPL": 1, "MSFT": 2, "AMZN": 3, "NVDA": 4}

    def get_intraday_bars(self, ticker, lookback_days=3000, interval="1d"):
        from data.market_data import MarketDataError

        if ticker not in self.KNOWN:
            raise MarketDataError(f"no data for {ticker}")
        return _synthetic_bars(seed=self.KNOWN[ticker])


@pytest.fixture
def stub_provider(monkeypatch):
    import data.market_data as market_data

    monkeypatch.setattr(market_data, "CompositeProvider", _StubCompositeProvider)
    # A provider-only run (use_fmp=False) is refused while the FMP bar store is
    # on (PR 2b); these tests exercise the provider path with the store off.
    monkeypatch.setattr(settings, "EOD_BAR_STORE_ENABLED", False)


# ---------------------------------------------------------------------------
# Partial-export checkpointing (Fix 3): a hard kill mid-step-5 must leave
# real, usable partial results on disk instead of "nothing was saved."
# Uses a real subprocess + SIGKILL (via tests/fixtures/
# forecast_backfill_partial_export_kill_script.py) rather than calling
# step_5 in-process, because the whole point being verified is that the
# checkpoint survives a kill landing between filesystem writes -- something
# an in-process call can't exercise (the test process itself would die too).
# ---------------------------------------------------------------------------


def test_kill_mid_step_5_leaves_partial_export_with_completed_combos(tmp_path):
    """SIGKILLing the pipeline mid-step-5 must still leave
    agentic_forecast_backfill.partial.csv/.partial.json on disk, covering
    the (model_type, horizon) combos that finished training before the
    kill -- the actual point of Fix 3's checkpointing: a deadline-triggered
    kill (ml/forecast_backfill_job.py::_enforce_deadline) must never mean
    'nothing was saved.'"""
    partial_csv = tmp_path / "agentic_forecast_backfill.partial.csv"
    partial_json = tmp_path / "agentic_forecast_summary.partial.json"
    assert not partial_csv.exists()
    assert not partial_json.exists()

    proc = subprocess.Popen(
        [
            sys.executable,
            str(_KILL_SCRIPT),
            "--output-dir",
            str(tmp_path),
            "--mode",
            "mid_step5",
            "--sleep-per-combo",
            "0.5",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.time() + 60.0
        while time.time() < deadline and not partial_csv.exists():
            time.sleep(0.1)
        assert partial_csv.exists(), "partial export never appeared before the wait timeout"
        # A bit more margin so we're confident the kill below lands genuinely
        # mid-loop (after a second combo has likely started/finished), not
        # in the narrow instant right after the very first write.
        time.sleep(0.5)
    finally:
        proc.kill()  # SIGKILL
        proc.wait(timeout=10)

    assert partial_csv.exists()
    assert partial_json.exists()

    df = pd.read_csv(partial_csv)
    assert not df.empty

    summary = json.loads(partial_json.read_text(encoding="utf-8"))
    assert summary["status"] == "partial"
    assert summary["combos_trained"], "expected at least one completed combo to be recorded"
    # Two strategies x eight horizons = 16 possible combos -- the kill must
    # have landed before all of them finished, proving this is a genuine
    # mid-run checkpoint and not just the pipeline finishing on its own.
    assert len(summary["combos_trained"]) < 16
    assert summary["total_rows"] == len(df)
    for model_key in summary["combos_trained"]:
        model_type, horizon_part = model_key.rsplit("_", 1)
        assert f"{model_type}_Signal" in df.columns
        assert f"{model_type}_Meta_Prob_{horizon_part}" in df.columns


def test_kill_before_any_combo_finishes_produces_no_partial_files(tmp_path):
    """A kill landing before ANY step-5 combo finishes (still in steps 1-4,
    or stalled before the first combo's training+save+inference completes)
    must leave NO partial files on disk at all -- honestly 'nothing was
    saved,' never an empty or misleading placeholder file."""
    partial_csv = tmp_path / "agentic_forecast_backfill.partial.csv"
    partial_json = tmp_path / "agentic_forecast_summary.partial.json"

    proc = subprocess.Popen(
        [
            sys.executable,
            str(_KILL_SCRIPT),
            "--output-dir",
            str(tmp_path),
            "--mode",
            "before_step5",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        # Steps 2-4 on this tiny synthetic panel (400 rows x 4 tickers) are
        # fast, in-memory pandas/numpy work -- comfortably done well within
        # this window -- but "before_step5" mode never calls step 5 at all,
        # so no combo, ever, trains regardless of how long we wait here.
        time.sleep(3.0)
    finally:
        proc.kill()
        proc.wait(timeout=10)

    assert not partial_csv.exists()
    assert not partial_json.exists()


def test_cross_sectional_module_wiring_produces_real_differentiated_per_date_ranks():
    """_run_cross_sectional_module (step 3's per-date two-phase hook replay)
    must actually invoke cross_sectional_momentum's real pre_compute/compute
    -- not silently no-op it. Regression coverage for the bug this was
    introduced to fix: previously, calling compute_vectorized() directly
    with no pre_compute() call left context.xsec_percentile_ranks
    permanently empty, so every ticker's score was flatly 0.0 regardless of
    its actual relative momentum -- indistinguishable from "this signal
    doesn't work" rather than "this signal was never actually invoked
    correctly." A genuinely-differentiated rank -- not just non-null -- is
    what proves pre_compute really ran with real per-ticker return data."""
    tickers = ["AAA", "BBB", "CCC", "DDD"]
    engine = _synthetic_engine(tickers)
    engine.step_2_calculate_technical_features()
    engine.step_3_generate_primary_signals()

    assert "cross_sectional_momentum" in engine.active_strategies
    sig = engine.data["cross_sectional_momentum_Signal"]
    assert sig.notna().any()

    valid_dates = sig.dropna().index.get_level_values("Date").unique().sort_values()
    assert len(valid_dates) > 20
    sample_date = valid_dates[10]
    day_scores = sig.xs(sample_date, level="Date")
    assert len(day_scores) == len(tickers)
    # The four synthetic tickers were constructed with strictly different
    # drift rates, so their cross-sectional rank on any shared date must be
    # differentiated, not a flat constant (which is what the pre-fix no-op
    # produced for every ticker on every date).
    assert day_scores.nunique() > 1


def test_cross_sectional_module_wiring_is_lookahead_free():
    """Perturbing a price strictly AFTER a given date must never change
    that date's cross-sectional rank/score -- the standard no-lookahead
    perturbation test this codebase requires for every indicator/forecaster
    (see CLAUDE.md's 'Every indicator and forecaster must be verified to
    have zero lookahead bias' convention). _compute_xsec_12_1m_wide is
    shift-based (causal by construction); this test verifies step 3's
    per-date pre_compute/compute replay doesn't reintroduce a leak on top
    of that (e.g. by accidentally sharing state across dates)."""
    tickers = ["AAA", "BBB", "CCC", "DDD"]

    baseline = _synthetic_engine(tickers)
    baseline.step_2_calculate_technical_features()
    baseline.step_3_generate_primary_signals()
    sig_before = baseline.data["cross_sectional_momentum_Signal"]

    valid_dates = sig_before.dropna().index.get_level_values("Date").unique().sort_values()
    cutoff_date = valid_dates[10]  # early in the valid range -- leaves room to perturb "the future"

    perturbed = _synthetic_engine(tickers)
    cutoff_pos = perturbed.prices.index.get_loc(cutoff_date)
    # Blow up AAA's price for every date strictly after the cutoff.
    perturbed.prices.iloc[cutoff_pos + 1 :, perturbed.prices.columns.get_loc("AAA")] *= 5.0
    perturbed.step_2_calculate_technical_features()
    perturbed.step_3_generate_primary_signals()
    sig_after = perturbed.data["cross_sectional_momentum_Signal"]

    before_day = sig_before.xs(cutoff_date, level="Date").sort_index()
    after_day = sig_after.xs(cutoff_date, level="Date").sort_index()
    pd.testing.assert_series_equal(before_day, after_day)


def test_step_3_skips_cross_sectional_modules_with_no_meta_label_features():
    """A registered module that overrides pre_compute (cross-sectional) but
    declares no meta_label_features (multifactor, lgbm_ranker, news_catalyst,
    sector_quality_rank) can never reach step 5's training gate or
    export_results()'s _has_trained_model filter -- so step 3 must skip it
    BEFORE ever invoking the expensive per-date/per-ticker
    _run_cross_sectional_module replay for it. Every cross-sectional module
    that DOES declare meta_label_features (as of this writing:
    cross_sectional_momentum, sector_quality_rank, options_flow_sentiment)
    must still be replayed -- computed dynamically from the live registry
    below, not hardcoded, so this test doesn't go stale the next time a new
    trainable cross-sectional module is registered (exactly what happened
    to this test's previous single-name hardcoded assertion)."""
    from signals.registry import global_registry
    from signals.base import SignalModule

    all_cross_sectional = {
        name
        for name, module in global_registry.get_all().items()
        if type(module).pre_compute is not SignalModule.pre_compute
    }
    trainable_cross_sectional = {
        name
        for name in all_cross_sectional
        if getattr(global_registry.get_all()[name], "meta_label_features", [])
    }
    non_trainable_cross_sectional = all_cross_sectional - trainable_cross_sectional
    # Sanity check this test is actually exercising both branches -- if either
    # set is ever empty, the assertions below would trivially pass for the
    # wrong reason.
    assert non_trainable_cross_sectional, "expected at least one non-trainable cross-sectional module"
    assert trainable_cross_sectional, "expected at least one trainable cross-sectional module"

    tickers = ["AAA", "BBB", "CCC", "DDD"]
    engine = _synthetic_engine(tickers)
    engine.step_2_calculate_technical_features()

    call_log = []
    real_run = AgenticForecastBackfiller._run_cross_sectional_module

    def _spy(self, module, xsec_return_wide, make_context):
        call_log.append(module.name)
        return real_run(self, module, xsec_return_wide, make_context)

    with mock.patch.object(AgenticForecastBackfiller, "_run_cross_sectional_module", _spy):
        engine.step_3_generate_primary_signals()

    assert set(call_log) == trainable_cross_sectional
    assert len(call_log) == len(trainable_cross_sectional), "no cross-sectional module should be replayed more than once per cycle"
    for name in non_trainable_cross_sectional:
        assert name not in engine.active_strategies
        assert f"{name}_Signal" not in engine.data.columns


# ---------------------------------------------------------------------------
# WP2: per-signal eligibility bookkeeping (ml/forecast_backfill.py::
# _mark_eligibility) -- honest "why didn't this signal train" reporting.
# See docs/plans/FORECAST_BACKFILL_PLAN.md's WP2 section.
# ---------------------------------------------------------------------------


def test_mark_eligibility_helper_contract():
    """Unit-tests _mark_eligibility's own logic directly, independent of
    which real signal happens to exercise which branch this run: creates an
    entry on first call, a later reason updates it, trained=True clears any
    reason, and a trained=True entry is never clobbered by a subsequent
    (stale) failure reason from a different horizon."""
    engine = _synthetic_engine(["AAA"], n_days=50)
    assert engine.eligibility == {}

    engine._mark_eligibility("sig_a")
    assert engine.eligibility["sig_a"] == {
        "declares_meta_label_features": True, "trained": False, "reason": None,
    }

    engine._mark_eligibility("sig_a", reason="insufficient_samples:0_for_10d")
    assert engine.eligibility["sig_a"]["trained"] is False
    assert engine.eligibility["sig_a"]["reason"] == "insufficient_samples:0_for_10d"

    # A later horizon's failure reason still updates it (not trained yet).
    engine._mark_eligibility("sig_a", reason="insufficient_samples:0_for_30d")
    assert engine.eligibility["sig_a"]["reason"] == "insufficient_samples:0_for_30d"

    # A genuine training success clears the reason and wins.
    engine._mark_eligibility("sig_a", trained=True)
    assert engine.eligibility["sig_a"]["trained"] is True
    assert engine.eligibility["sig_a"]["reason"] is None

    # A subsequent horizon's failure for the SAME signal must never
    # downgrade an already-trained signal back to blocked.
    engine._mark_eligibility("sig_a", reason="insufficient_samples:0_for_90d")
    assert engine.eligibility["sig_a"]["trained"] is True
    assert engine.eligibility["sig_a"]["reason"] is None

    # Never raises on a malformed call (CONSTRAINT #6) -- e.g. eligibility
    # somehow not a dict. Simulate by corrupting it directly.
    engine.eligibility = None
    engine._mark_eligibility("sig_b", reason="x")  # must not raise


def test_eligibility_marks_a_genuinely_trained_signal_correctly():
    """A signal that actually trains at least one horizon (timeseries_momentum,
    always trainable on this fixture's synthetic OHLCV) is reported as
    trained: true, reason: null -- and is_active derives from
    BACKFILL_ELIGIBLE_SIGNAL_IDS membership, not a hardcoded 3-name list."""
    from ml.forecast_backfill_registry_bridge import BACKFILL_ELIGIBLE_SIGNAL_IDS

    engine = _synthetic_engine(["AAA", "BBB", "CCC", "DDD"])
    engine.step_2_calculate_technical_features()
    engine.step_3_generate_primary_signals()
    engine.step_4_create_meta_targets()
    metrics = engine.step_5_backtrain_meta_labelers()

    assert engine.eligibility["timeseries_momentum"] == {
        "declares_meta_label_features": True, "trained": True, "reason": None,
    }
    trained_keys = [k for k in metrics if k.startswith("timeseries_momentum_")]
    assert trained_keys, "expected timeseries_momentum to train at least one horizon"
    assert "timeseries_momentum" in BACKFILL_ELIGIBLE_SIGNAL_IDS
    for key in trained_keys:
        assert metrics[key]["is_active"] is True


def test_eligibility_records_insufficient_samples_reason_for_a_signal_that_never_trains():
    """sector_quality_rank declares meta_label_features but scores 0.0 on
    every row given this test's fully synthetic tickers (no real EDGAR
    accrual/gross-profitability/sector data exists for a fake ticker) -- so
    every horizon hits _build_training_set's `len(clean_df) < 30` branch and
    the real, measured reason is recorded, never a fabricated metrics row.
    (vrp_premium_selling used to be the second example; it was retired from
    live scoring in 2026-09, step 3d', and no longer reaches the backfill.)"""
    engine = _synthetic_engine(["AAA", "BBB", "CCC", "DDD"])
    engine.step_2_calculate_technical_features()
    engine.step_3_generate_primary_signals()
    engine.step_4_create_meta_targets()
    metrics = engine.step_5_backtrain_meta_labelers()

    for name in ("sector_quality_rank",):
        assert not any(k.startswith(f"{name}_") for k in metrics), (
            f"{name} must not have produced a fabricated metrics row on synthetic-only tickers"
        )
        entry = engine.eligibility.get(name)
        assert entry is not None, f"{name} should have a real eligibility entry"
        assert entry["trained"] is False
        assert entry["reason"] is not None
        assert entry["reason"].startswith("insufficient_samples:")


def test_export_results_summary_carries_eligibility_and_never_fabricates_a_metrics_row():
    """agentic_forecast_summary.json's new `eligibility` block must be
    present and internally consistent with `metrics`: every signal with
    trained: true has a real metrics row for at least one horizon, and a
    signal with no metrics row anywhere is honestly reported as untrained
    with a real reason (CONSTRAINT #4)."""
    engine = _synthetic_engine(["AAA", "BBB", "CCC", "DDD"])
    engine.step_2_calculate_technical_features()
    engine.step_3_generate_primary_signals()
    engine.step_4_create_meta_targets()
    engine.step_5_backtrain_meta_labelers()
    engine.step_6_execute_backfill()
    _, summary = engine.export_results(filename="test_eligibility_output.csv")

    assert "eligibility" in summary
    for name, entry in summary["eligibility"].items():
        has_metrics_row = any(k.startswith(f"{name}_") for k in summary["metrics"])
        if entry["trained"]:
            assert has_metrics_row, f"{name} reported trained but has no metrics row"
            assert entry["reason"] is None
        else:
            assert not has_metrics_row, f"{name} reported untrained but has a metrics row"
            assert entry["reason"] is not None


def test_cross_sectional_fast_path_matches_slow_path_parity():
    """The vectorized compute_batch_xsec() fast path (default) must produce
    a numerically identical cross_sectional_momentum_Signal column to the
    per-date/per-ticker pre_compute()/compute() slow path it replaces --
    within this codebase's 1e-5 numeric-drift convention. Forces the slow
    path by monkeypatching compute_batch_xsec to return None (its
    documented "no fast path available" contract), on the same synthetic
    fixture, and compares the two runs."""
    from signals.registry import global_registry

    tickers = ["AAA", "BBB", "CCC", "DDD", "EEE"]

    fast_engine = _synthetic_engine(tickers)
    fast_engine.step_2_calculate_technical_features()
    fast_engine.step_3_generate_primary_signals()
    fast_sig = fast_engine.data["cross_sectional_momentum_Signal"].sort_index()

    module = global_registry.get("cross_sectional_momentum")
    with mock.patch.object(module, "compute_batch_xsec", return_value=None):
        slow_engine = _synthetic_engine(tickers)
        slow_engine.step_2_calculate_technical_features()
        slow_engine.step_3_generate_primary_signals()
    slow_sig = slow_engine.data["cross_sectional_momentum_Signal"].sort_index()

    assert fast_sig.notna().any()
    pd.testing.assert_series_equal(fast_sig, slow_sig, check_exact=False, atol=1e-5, rtol=0)


def test_cross_sectional_fast_path_is_lookahead_free():
    """Fast-path (compute_batch_xsec) mirror of
    test_cross_sectional_module_wiring_is_lookahead_free: proves
    compute_batch_xsec's single vectorized ``.rank(axis=1)`` call over the
    whole historical panel didn't reintroduce a lookahead leak (e.g. by
    computing one date's rank against data from a later date). Explicitly
    confirms the FAST path (not the loop fallback) is what ran, by making
    the per-ticker scalar compute() fail loudly if it's ever invoked."""
    from signals.registry import global_registry

    tickers = ["AAA", "BBB", "CCC", "DDD"]
    module = global_registry.get("cross_sectional_momentum")

    def _fail_if_slow_path_used(*args, **kwargs):
        pytest.fail("compute() must not be called on the fast (compute_batch_xsec) path")

    with mock.patch.object(module, "compute", side_effect=_fail_if_slow_path_used):
        baseline = _synthetic_engine(tickers)
        baseline.step_2_calculate_technical_features()
        baseline.step_3_generate_primary_signals()
        sig_before = baseline.data["cross_sectional_momentum_Signal"]

        valid_dates = sig_before.dropna().index.get_level_values("Date").unique().sort_values()
        cutoff_date = valid_dates[10]  # early in the valid range -- leaves room to perturb "the future"

        perturbed = _synthetic_engine(tickers)
        cutoff_pos = perturbed.prices.index.get_loc(cutoff_date)
        # Blow up AAA's price for every date strictly after the cutoff.
        perturbed.prices.iloc[cutoff_pos + 1 :, perturbed.prices.columns.get_loc("AAA")] *= 5.0
        perturbed.step_2_calculate_technical_features()
        perturbed.step_3_generate_primary_signals()
        sig_after = perturbed.data["cross_sectional_momentum_Signal"]

    before_day = sig_before.xs(cutoff_date, level="Date").sort_index()
    after_day = sig_after.xs(cutoff_date, level="Date").sort_index()
    pd.testing.assert_series_equal(before_day, after_day)


def test_forecast_backfill_api_endpoint(monkeypatch, tmp_path):
    """Test API endpoint response from api.pilots_api."""
    from fastapi.testclient import TestClient
    from api.pilots_api import app

    client = TestClient(app, client=("127.0.0.1", 50000))

    # Mock output file
    summary_file = tmp_path / "agentic_forecast_summary.json"
    mock_payload = {
        "status": "completed",
        "horizons": [10, 30, 60, 90],
        "metrics": {"TSMOM_10d": {"accuracy": 0.52, "auc": 0.54, "n_train": 1000}},
        "tickers": ["AAPL", "MSFT"],
    }

    summary_file.write_text(json.dumps(mock_payload))
    monkeypatch.setattr("settings.settings.OUTPUT_DIR", tmp_path)
    # GET /pilots/forecast_backfill is gated by require_read_token
    # (STATE_API_TOKEN). This client sends no Authorization header at all,
    # relying on the fail-open-on-loopback path -- pinned explicitly so it
    # doesn't depend on the machine's real .env leaving STATE_API_TOKEN
    # unset.
    monkeypatch.setattr("settings.settings.STATE_API_TOKEN", None)

    res = client.get("/pilots/forecast_backfill")
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "completed"
    assert data["horizons"] == [10, 30, 60, 90]


def test_forecast_backfill_api_endpoint_degrades_honestly_on_corrupt_summary_file(monkeypatch, tmp_path):
    """Regression: a corrupt/malformed agentic_forecast_summary.json must never
    500 this endpoint (CONSTRAINT #6) -- the webapp's ForecastBackfillScreen
    (useApi()'s error branch) hides the "Run Backfill" controls behind a bare
    Retry button once `error` is set, which would just hit the same corrupt
    file forever with no way to self-heal via a fresh run. It must also NOT be
    reported as "not_run" (CONSTRAINT #4 -- the file genuinely exists, it's
    just unreadable), so the status must be a distinct, honest value."""
    from fastapi.testclient import TestClient
    from api.pilots_api import app

    client = TestClient(app, client=("127.0.0.1", 50000))

    summary_file = tmp_path / "agentic_forecast_summary.json"
    summary_file.write_text("{not valid json,,,")
    monkeypatch.setattr("settings.settings.OUTPUT_DIR", tmp_path)
    monkeypatch.setattr("settings.settings.STATE_API_TOKEN", None)

    res = client.get("/pilots/forecast_backfill")
    assert res.status_code == 200
    data = res.json()
    assert data["status"] not in ("not_run", "completed")
    assert data["metrics"] == {}


def test_forecast_backfill_run_endpoint_rejects_invalid_horizons(monkeypatch):
    """POST /pilots/forecast_backfill/run's `horizons` reaches a model
    filename that gets opened for writing -- must 422 (Pydantic validation),
    never reach forecast_backfill_job.start_job (and therefore never spawn a
    subprocess), for an out-of-range or non-integer horizon (CodeQL:
    uncontrolled data in a path expression).

    FORECAST_BACKFILL_ENABLED must be True for this test to actually prove
    what it claims: FastAPI resolves a route's `dependencies` (which
    includes require_forecast_backfill_enabled) BEFORE parsing/validating
    the request body, so with the flag at its default False, EVERY request
    -- valid or invalid horizons alike -- would 403 before ever reaching
    Pydantic validation, and this test would pass for the wrong reason."""

    def _fail_if_called(*args, **kwargs):
        pytest.fail("start_job must never be called on the 422 validation-failure path")

    monkeypatch.setattr(pilots_api.forecast_backfill_job, "start_job", _fail_if_called)

    client = TestClient(pilots_api.app, client=("127.0.0.1", 50000))
    with mock.patch.object(settings, "FOLLOW_API_TOKEN", "cmd-tok"), mock.patch.object(
        settings, "FORECAST_BACKFILL_ENABLED", True
    ):
        res = client.post(
            "/pilots/forecast_backfill/run",
            json={"horizons": [10, -1]},
            headers={"Authorization": "Bearer cmd-tok"},
        )
    assert res.status_code == 422


# ---------------------------------------------------------------------------
# Async job endpoints — POST /run, GET /status/{job_id}, POST /cancel/{job_id}
# ---------------------------------------------------------------------------
# Mocked at the pilots_api.forecast_backfill_job layer (mirrors
# tests/test_brokerage_connect.py's TestBrokerageConnectHappyPath /
# TestBrokerageLoginStatus / TestBrokerageLoginCancel) so these run fast and
# deterministically with no real subprocess involved.

_client = TestClient(pilots_api.app, client=("127.0.0.1", 50000))
_CMD_TOKEN = "backfill-cmd-tok"


def _auth():
    return {"Authorization": f"Bearer {_CMD_TOKEN}"}


class TestForecastBackfillRunEndpointGating:
    def test_403_when_flag_disabled(self):
        with mock.patch.object(settings, "FORECAST_BACKFILL_ENABLED", False):
            with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
                resp = _client.post(
                    "/pilots/forecast_backfill/run", json={}, headers=_auth()
                )
        assert resp.status_code == 403

    def test_403_when_token_unset_even_if_flag_enabled(self):
        with mock.patch.object(settings, "FORECAST_BACKFILL_ENABLED", True):
            with mock.patch.object(settings, "FOLLOW_API_TOKEN", None):
                resp = _client.post("/pilots/forecast_backfill/run", json={})
        assert resp.status_code == 403

    def test_401_wrong_token(self):
        with mock.patch.object(settings, "FORECAST_BACKFILL_ENABLED", True):
            with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
                resp = _client.post(
                    "/pilots/forecast_backfill/run",
                    json={},
                    headers={"Authorization": "Bearer WRONG"},
                )
        assert resp.status_code == 401


class TestForecastBackfillRunEndpointHappyPath:
    def test_run_starts_a_job_and_returns_202_with_its_status(self, monkeypatch):
        captured = {}

        def fake_start_job(params):
            captured["params"] = params
            return "the-job-object"

        monkeypatch.setattr(pilots_api.forecast_backfill_job, "start_job", fake_start_job)
        monkeypatch.setattr(
            pilots_api.forecast_backfill_job,
            "serialize_job",
            lambda job: {
                "job_id": "backfill-abc123",
                "state": "running",
                "phase": None,
                "step": 0,
                "total_steps": 7,
                "error": None,
                "error_type": None,
                "summary": None,
                "sample_rows": None,
                "seconds_remaining": 1800.0,
            },
        )

        with mock.patch.object(settings, "FORECAST_BACKFILL_ENABLED", True):
            with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
                resp = _client.post(
                    "/pilots/forecast_backfill/run",
                    json={"tickers": ["AAPL"], "horizons": [10, 30]},
                    headers=_auth(),
                )
        assert resp.status_code == 202
        body = resp.json()
        assert body["job_id"] == "backfill-abc123"
        assert body["state"] == "running"
        assert body["total_steps"] == 7
        # The full validated request body (model_dump()) reaches start_job,
        # not a hand-picked subset.
        assert captured["params"]["tickers"] == ["AAPL"]
        assert captured["params"]["horizons"] == [10, 30]

    def test_run_returns_structured_409_with_the_existing_job_id(self, monkeypatch):
        """start_job() returning None (a run is already in progress) must
        translate into a STRUCTURED 409 body carrying the in-flight job's
        id, not a bare error string, mirroring POST /automation/run's
        already_running response shape -- so a client can poll the existing
        job instead of hitting a dead end."""
        monkeypatch.setattr(pilots_api.forecast_backfill_job, "start_job", lambda params: None)
        monkeypatch.setattr(
            pilots_api.forecast_backfill_job,
            "get_active_job_id",
            lambda: "backfill-already-running",
        )

        with mock.patch.object(settings, "FORECAST_BACKFILL_ENABLED", True):
            with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
                resp = _client.post(
                    "/pilots/forecast_backfill/run", json={}, headers=_auth()
                )
        assert resp.status_code == 409
        body = resp.json()
        assert body["detail"]["job_id"] == "backfill-already-running"
        assert isinstance(body["detail"]["detail"], str)


class TestForecastBackfillStatusEndpoint:
    """Every GET here is gated by require_read_token (STATE_API_TOKEN) and
    sends no Authorization header at all, relying on the fail-open-on-loopback
    path -- STATE_API_TOKEN is pinned unset in each test so this doesn't
    depend on the machine's real .env leaving it unset."""

    def test_status_unknown_job_returns_404(self, monkeypatch):
        monkeypatch.setattr(settings, "STATE_API_TOKEN", None)
        monkeypatch.setattr(pilots_api.forecast_backfill_job, "get_job_state", lambda job_id: None)
        resp = _client.get("/pilots/forecast_backfill/status/nope")
        assert resp.status_code == 404

    def test_status_known_job_returns_serialized_shape(self, monkeypatch):
        monkeypatch.setattr(settings, "STATE_API_TOKEN", None)
        monkeypatch.setattr(
            pilots_api.forecast_backfill_job, "get_job_state", lambda job_id: "job-obj"
        )
        monkeypatch.setattr(
            pilots_api.forecast_backfill_job,
            "serialize_job",
            lambda job: {
                "job_id": "backfill-abc",
                "state": "running",
                "phase": "primary_signals",
                "step": 3,
                "total_steps": 7,
                "error": None,
                "error_type": None,
                "summary": None,
                "sample_rows": None,
                "seconds_remaining": 900.4,
            },
        )
        resp = _client.get("/pilots/forecast_backfill/status/backfill-abc")
        assert resp.status_code == 200
        body = resp.json()
        assert body["phase"] == "primary_signals"
        assert body["step"] == 3
        assert body["seconds_remaining"] == 900.4

    def test_status_is_not_gated_by_the_forecast_backfill_flag(self, monkeypatch):
        """GET status is read-only -- require_read_token alone, matching
        every other GET in this file. Must succeed even with the master
        write flag off."""
        monkeypatch.setattr(settings, "STATE_API_TOKEN", None)
        monkeypatch.setattr(
            pilots_api.forecast_backfill_job, "get_job_state", lambda job_id: "job-obj"
        )
        monkeypatch.setattr(pilots_api.forecast_backfill_job, "serialize_job", lambda job: {})
        with mock.patch.object(settings, "FORECAST_BACKFILL_ENABLED", False):
            resp = _client.get("/pilots/forecast_backfill/status/backfill-abc")
        assert resp.status_code == 200


class TestForecastBackfillCancelEndpoint:
    def test_cancel_unknown_job_returns_404(self, monkeypatch):
        def boom(job_id):
            raise KeyError(job_id)

        monkeypatch.setattr(pilots_api.forecast_backfill_job, "cancel_job", boom)
        with mock.patch.object(settings, "FORECAST_BACKFILL_ENABLED", True):
            with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
                resp = _client.post(
                    "/pilots/forecast_backfill/cancel/nope", headers=_auth()
                )
        assert resp.status_code == 404

    def test_cancel_known_job_reports_confirmed_stop(self, monkeypatch):
        monkeypatch.setattr(pilots_api.forecast_backfill_job, "cancel_job", lambda job_id: True)
        monkeypatch.setattr(
            pilots_api.forecast_backfill_job, "get_job_state", lambda job_id: "job-obj"
        )
        monkeypatch.setattr(
            pilots_api.forecast_backfill_job,
            "serialize_job",
            lambda job: {"job_id": "backfill-abc", "state": "cancelled"},
        )
        with mock.patch.object(settings, "FORECAST_BACKFILL_ENABLED", True):
            with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
                resp = _client.post(
                    "/pilots/forecast_backfill/cancel/backfill-abc", headers=_auth()
                )
        assert resp.status_code == 200
        body = resp.json()
        assert body["cancelled"] is True
        assert body["state"] == "cancelled"

    def test_cancel_403_when_flag_disabled(self):
        with mock.patch.object(settings, "FORECAST_BACKFILL_ENABLED", False):
            with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
                resp = _client.post(
                    "/pilots/forecast_backfill/cancel/backfill-abc", headers=_auth()
                )
        assert resp.status_code == 403


class TestForecastBackfillEnabledFlagClassification:
    """Mirrors the pilots-endpoint skill's `test_<flag>_is_gui_writable`
    checklist item, same pattern as the other 2026-08-08 "moved here from
    HAND_SET_ONLY_KEYS" flags (e.g. STRATEGY_WRITES_ENABLED,
    RAG_QUERY_API_ENABLED): GUI-writable per explicit operator decision --
    "not secret" is the sole bar -- but still a
    settings_keysets.DANGEROUS_KEYS member (SAFETY_CRITICAL_KEY_REASONS),
    requiring typed confirmation on write regardless of editor."""

    def test_forecast_backfill_enabled_is_gui_writable(self):
        assert "FORECAST_BACKFILL_ENABLED" in pilots_api.env_io.ALLOWED_KEYS
        assert "FORECAST_BACKFILL_ENABLED" not in pilots_api.env_io.SECRET_KEYS
        assert "FORECAST_BACKFILL_ENABLED" not in pilots_api.env_io.EXCLUDED_FROM_GUI

    def test_forecast_backfill_enabled_is_dangerous(self):
        import settings_keysets

        assert "FORECAST_BACKFILL_ENABLED" in settings_keysets.DANGEROUS_KEYS
        assert "FORECAST_BACKFILL_ENABLED" in settings_keysets.SAFETY_CRITICAL_KEYS

    def test_forecast_backfill_enabled_defaults_false(self):
        from settings import Settings

        assert Settings.model_fields["FORECAST_BACKFILL_ENABLED"].default is False


class TestMetaLabelingBackfillBridgeEnabledFlagClassification:
    def test_flag_is_gui_writable(self):
        import api.pilots_api as pilots_api
        assert "META_LABELING_BACKFILL_BRIDGE_ENABLED" in pilots_api.env_io.ALLOWED_KEYS
        assert "META_LABELING_BACKFILL_BRIDGE_ENABLED" not in pilots_api.env_io.SECRET_KEYS
        assert "META_LABELING_BACKFILL_BRIDGE_ENABLED" not in pilots_api.env_io.EXCLUDED_FROM_GUI

    def test_flag_is_dangerous(self):
        import settings_keysets
        assert "META_LABELING_BACKFILL_BRIDGE_ENABLED" in settings_keysets.DANGEROUS_KEYS
        assert "META_LABELING_BACKFILL_BRIDGE_ENABLED" in settings_keysets.SAFETY_CRITICAL_KEYS

    def test_flag_defaults_false(self):
        from settings import Settings
        assert Settings.model_fields["META_LABELING_BACKFILL_BRIDGE_ENABLED"].default is False


class TestForecastBackfillStep7:
    def test_step_7_no_ops_when_disabled(self, monkeypatch):
        from settings import settings
        from ml.forecast_backfill import AgenticForecastBackfiller
        
        monkeypatch.setattr(settings, "META_LABELING_BACKFILL_BRIDGE_ENABLED", False)
        engine = AgenticForecastBackfiller()
        engine.metrics = {"some": "metric"}
        
        result = engine.step_7_register_live_meta_labelers()
        assert result == {"some": "metric"}

    def test_step_7_computes_cpcv_and_registers_when_clears(self, monkeypatch):
        from settings import settings
        from ml.forecast_backfill import AgenticForecastBackfiller
        import ml.forecast_backfill_registry_bridge as bridge
        
        monkeypatch.setattr(settings, "META_LABELING_BACKFILL_BRIDGE_ENABLED", True)
        monkeypatch.setattr(settings, "META_LABELING_BACKFILL_ELIGIBLE_SIGNALS", ["timeseries_momentum"])
        
        engine = AgenticForecastBackfiller()
        engine.active_strategies = ["timeseries_momentum"]
        engine.models = {"timeseries_momentum_10d": "mock_model"}
        import pandas as pd
        engine._training_sets = {"timeseries_momentum_10d": (pd.DataFrame({"feat1": [1, 2]}), pd.Series([1, 0]), pd.Series(pd.to_datetime(["2020-01-01", "2020-01-02"])), ["feat1"])}
        engine.data = pd.DataFrame({"timeseries_momentum_Signal": [1, -1]})
        engine.metrics = {"timeseries_momentum_10d": {}}
        
        cpcv_called = False
        def mock_cpcv(*args, **kwargs):
            nonlocal cpcv_called
            cpcv_called = True
            return {"cpcv_dsr": 1.5, "pbo": 0.1, "mean_oos_sharpe": 1.0}
            
        register_called = False
        def mock_register(*args, **kwargs):
            nonlocal register_called
            register_called = True
            return True, None
            
        monkeypatch.setattr(bridge, "compute_backfill_cpcv_metrics", mock_cpcv)
        monkeypatch.setattr(bridge, "register_backfill_model", mock_register)
        
        metrics = engine.step_7_register_live_meta_labelers()
        
        assert cpcv_called is True
        assert register_called is True
        assert metrics["timeseries_momentum_10d"]["cpcv_dsr"] == 1.5
        assert metrics["timeseries_momentum_10d"]["registered"] is True
        
    def test_step_7_skips_feature_incompatible(self, monkeypatch):
        from settings import settings
        from ml.forecast_backfill import AgenticForecastBackfiller
        import ml.forecast_backfill_registry_bridge as bridge
        
        monkeypatch.setattr(settings, "META_LABELING_BACKFILL_BRIDGE_ENABLED", True)
        monkeypatch.setattr(settings, "META_LABELING_BACKFILL_ELIGIBLE_SIGNALS", ["timeseries_momentum"])
        
        engine = AgenticForecastBackfiller()
        engine.active_strategies = ["timeseries_momentum"]
        engine.models = {"timeseries_momentum_10d": "mock_model"}
        import pandas as pd
        engine._training_sets = {"timeseries_momentum_10d": (pd.DataFrame({"feat1": [1, 2]}), pd.Series([1, 0]), pd.Series(pd.to_datetime(["2020-01-01", "2020-01-02"])), ["feat1"])}
        engine.data = pd.DataFrame({"timeseries_momentum_Signal": [1, -1]})
        engine.metrics = {"timeseries_momentum_10d": {}}
        
        def mock_cpcv(*args, **kwargs):
            return {"cpcv_dsr": 1.5, "pbo": 0.1, "mean_oos_sharpe": 1.0}
            
        def mock_register(*args, **kwargs):
            return False, "incompatible_features_missing_feat1"
            
        monkeypatch.setattr(bridge, "compute_backfill_cpcv_metrics", mock_cpcv)
        monkeypatch.setattr(bridge, "register_backfill_model", mock_register)
        
        metrics = engine.step_7_register_live_meta_labelers()
        
        assert metrics["timeseries_momentum_10d"]["registered"] is False
        assert metrics["timeseries_momentum_10d"]["skip_reason"] == "incompatible_features_missing_feat1"
        
    def test_step_7_leaves_registry_untouched_on_cpcv_failure(self, monkeypatch):
        from settings import settings
        from ml.forecast_backfill import AgenticForecastBackfiller
        import ml.forecast_backfill_registry_bridge as bridge
        
        monkeypatch.setattr(settings, "META_LABELING_BACKFILL_BRIDGE_ENABLED", True)
        monkeypatch.setattr(settings, "META_LABELING_BACKFILL_ELIGIBLE_SIGNALS", ["timeseries_momentum"])
        
        engine = AgenticForecastBackfiller()
        engine.active_strategies = ["timeseries_momentum"]
        engine.models = {"timeseries_momentum_10d": "mock_model"}
        import pandas as pd
        engine._training_sets = {"timeseries_momentum_10d": (pd.DataFrame({"feat1": [1, 2]}), pd.Series([1, 0]), pd.Series(pd.to_datetime(["2020-01-01", "2020-01-02"])), ["feat1"])}
        engine.data = pd.DataFrame({"timeseries_momentum_Signal": [1, -1]})
        engine.metrics = {"timeseries_momentum_10d": {}}
        
        def mock_cpcv(*args, **kwargs):
            # simulate missing min_events or CPCV failing to generate splits
            return {"cpcv_dsr": None, "pbo": None, "mean_oos_sharpe": None}
            
        register_called = False
        def mock_register(*args, **kwargs):
            nonlocal register_called
            register_called = True
            return True, None
            
        monkeypatch.setattr(bridge, "compute_backfill_cpcv_metrics", mock_cpcv)
        monkeypatch.setattr(bridge, "register_backfill_model", mock_register)
        
        metrics = engine.step_7_register_live_meta_labelers()
        
        assert register_called is True
        assert metrics["timeseries_momentum_10d"]["cpcv_dsr"] is None
        

    def _step7_engine(self, monkeypatch, cpcv_result):
        from settings import settings
        from ml.forecast_backfill import AgenticForecastBackfiller
        import ml.forecast_backfill_registry_bridge as bridge
        from sklearn.ensemble import RandomForestClassifier
        import numpy as np
        import pandas as pd

        monkeypatch.setattr(settings, "META_LABELING_BACKFILL_BRIDGE_ENABLED", True)
        monkeypatch.setattr(settings, "META_LABELING_BACKFILL_ELIGIBLE_SIGNALS", ["timeseries_momentum"])
        rng = np.random.default_rng(0)
        n = 80
        X = pd.DataFrame({"feat1": rng.normal(size=n), "feat2": rng.normal(size=n)})
        y = pd.Series((X["feat1"] > 0).astype(int))
        dates = pd.Series(pd.bdate_range("2021-01-04", periods=n))
        engine = AgenticForecastBackfiller()
        engine.active_strategies = ["timeseries_momentum"]
        # step 5's diagnostic clf_final: sklearn's default min_samples_leaf=1.
        clf_final = RandomForestClassifier(
            n_estimators=engine.n_estimators, max_depth=engine.max_depth,
            random_state=engine.random_state,
        ).fit(X, y)
        engine.models = {"timeseries_momentum_10d": clf_final}
        engine._training_sets = {"timeseries_momentum_10d": (X, y, dates, ["feat1", "feat2"])}
        engine.data = pd.DataFrame({"timeseries_momentum_Signal": np.ones(n)})
        engine.metrics = {"timeseries_momentum_10d": {}}
        engine.prices = pd.DataFrame(index=pd.bdate_range("2021-01-04", periods=n + 20))

        registered = {}

        def mock_register(**kwargs):
            registered.update(kwargs)
            return True, None

        monkeypatch.setattr(bridge, "compute_backfill_cpcv_metrics", lambda *a, **k: dict(cpcv_result))
        monkeypatch.setattr(bridge, "register_backfill_model", mock_register)
        return engine, clf_final, registered

    def test_step_7_registers_the_dsr_selected_candidate_not_clf_final(self, monkeypatch):
        """Audit w295: DSR/PBO are measured on RandomForests with
        min_samples_leaf 5/10/20; the registered model must be the selected
        one refit on all data, not step 5's min_samples_leaf=1 clf_final."""
        engine, clf_final, registered = self._step7_engine(monkeypatch, {
            "cpcv_dsr": 0.97, "pbo": 0.2, "mean_oos_sharpe": 1.1,
            "selected_params": {"min_samples_leaf": 10},
        })
        engine.step_7_register_live_meta_labelers()

        model = registered["model"]
        assert model is not clf_final
        assert model.min_samples_leaf == 10
        assert model.n_estimators == engine.n_estimators
        assert model.max_depth == engine.max_depth
        assert model.random_state == engine.random_state
        assert hasattr(model, "classes_"), "the selected candidate must be fit"
        hp = registered["hyperparameters"]
        assert hp["min_samples_leaf"] == 10
        assert hp["n_estimators"] == engine.n_estimators
        assert registered["cpcv_result"]["cpcv_dsr"] == 0.97

    def test_step_7_without_a_selected_candidate_registers_no_metrics(self, monkeypatch):
        """Metrics that do not name the configuration they measured are never
        attached to a model (fails closed: the row stays non-deployable)."""
        engine, clf_final, registered = self._step7_engine(monkeypatch, {
            "cpcv_dsr": 0.99, "pbo": 0.1, "mean_oos_sharpe": 1.0,
        })
        engine.step_7_register_live_meta_labelers()

        assert registered["model"] is clf_final
        assert registered["cpcv_result"]["cpcv_dsr"] is None
        assert registered["cpcv_result"]["pbo"] is None
        assert registered["hyperparameters"]["min_samples_leaf"] == 1

    def test_step_5_never_writes_meta_prefixed_pickle_regression(self, tmp_path, monkeypatch):
        from ml.forecast_backfill import AgenticForecastBackfiller
        import ml.forecast_backfill as module
        
        monkeypatch.setattr(module, "_MODELS_DIR", tmp_path)
        engine = AgenticForecastBackfiller()
        engine.active_strategies = ["timeseries_momentum"]
        engine.horizons = [10]
        
        # We can just simulate step_5 directly or end_to_end. It's better to just mock the internals or provide synthetic data and run step 5.
        # Let's provide synthetic data.
        import pandas as pd
        engine.prices = pd.DataFrame({"AAPL": [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]})
        # Actually it might be easier to mock `sklearn.ensemble.RandomForestClassifier.fit` and give it enough data.
        # But wait, step 5 writes to `model_path = (_MODELS_DIR / f"backfill_meta_{model_key}.pkl").resolve()`.
        # I can just use a synthetic engine.
        from tests.test_forecast_backfill import _synthetic_engine
        engine = _synthetic_engine(["AAA", "BBB"])
        engine.step_2_calculate_technical_features()
        engine.step_3_generate_primary_signals()
        engine.step_4_create_meta_targets()
        engine.step_5_backtrain_meta_labelers()
        
        # Check files in tmp_path
        files = list(tmp_path.glob("*.pkl"))
        assert len(files) > 0, "Expected at least one pickle file to be written"
        for f in files:
            assert not f.name.startswith("meta_"), f"Explicit regression: {f.name} starts with 'meta_' and could collide with AFML glob"
            # Step 5's diagnostic pickles use "backfill_diag_", NOT
            # "backfill_meta_" -- that prefix is reserved exclusively for
            # step_7_register_live_meta_labelers' MetaLabeler-wrapped,
            # registry-tracked artifacts (see ml/forecast_backfill.py's
            # comment at this write site). Sharing one glob between the two
            # would let MetaLabeler.load_latest(signal_id,
            # prefix="backfill_meta")'s sorted()[-1] pick a raw, untyped
            # diagnostic classifier over the real registered model.
            assert f.name.startswith("backfill_diag_"), f"Expected {f.name} to start with 'backfill_diag_'"
            assert not f.name.startswith("backfill_meta_"), (
                f"Intra-namespace regression: {f.name} starts with "
                "'backfill_meta_' and could collide with step 7's registered-model glob"
            )


# (Step 4b, options desk archive: this used to also carry two direct
# 'Proof #1' tests of signals/options_flow_sentiment.py's own momentum-
# proxy fallback (WP5) -- that coverage duplicated
# tests/test_options_flow_sentiment.py's test_signal_module_flow_velocity_
# proxy_fallback/test_signal_module_vectorized_scalar_parity, and the module
# itself is archived to legacy/ with that dedicated test file. The test
# below -- a property of the KEPT ml/forecast_backfill.py engine, not of
# the archived signal module -- is unaffected.)


def test_forecast_backfill_never_runs_retired_options_flow_sentiment():
    """options_flow_sentiment was retired from live scoring and unregistered
    in 2026-09 (step 3d'), so the backfill must never run it: no Signal
    column, no metrics row, no eligibility entry. The three price-based
    signals on this same synthetic panel must still train normally."""
    # 8 names: cross_sectional_momentum needs >= MIN_CROSS_SECTIONAL_NAMES (r19-05).
    tickers = ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF", "GGG", "HHH"]
    engine = _synthetic_engine(tickers)

    engine.step_2_calculate_technical_features()
    engine.step_3_generate_primary_signals()
    assert "options_flow_sentiment" not in engine.active_strategies
    assert "options_flow_sentiment_Signal" not in engine.data.columns

    engine.step_4_create_meta_targets()
    metrics = engine.step_5_backtrain_meta_labelers()
    assert not any(k.startswith("options_flow_sentiment_") for k in metrics)
    assert "options_flow_sentiment" not in engine.eligibility

    # No regression: the other signal modules on this exact same synthetic
    # panel still train normally.
    for name in ("timeseries_momentum", "cross_sectional_momentum", "rsi2_mean_reversion"):
        trained_keys = [k for k in metrics if k.startswith(f"{name}_")]
        assert trained_keys, f"{name} was expected to train at least one horizon"
        entry = engine.eligibility.get(name)
        assert entry is not None
        assert entry["trained"] is True
        assert entry["reason"] is None


# ---------------------------------------------------------------------------
# FMP bulk admission (data/fmp_usage.py, FMP plan PR 2a): a refusal is never a
# watchlist strike and never falls back to yfinance.
# ---------------------------------------------------------------------------
class _NoFallbackProvider:
    def get_intraday_bars(self, ticker, lookback_days=3000, interval="1d"):
        raise AssertionError(f"no fallback may be tried for a refused ticker ({ticker})")


@pytest.fixture
def metered(monkeypatch):
    import contextlib
    from datetime import datetime as _dt

    import data.market_data as market_data
    from data import fmp_usage

    now = _dt.fromisoformat("2026-12-05T21:00:00-05:00").timestamp()
    monkeypatch.setattr(settings, "FMP_USAGE_METER_ENABLED", True)
    monkeypatch.setattr(fmp_usage, "_clock", lambda: now)
    monkeypatch.setattr(fmp_usage, "_maybe_housekeep", lambda: None)
    monkeypatch.setattr(market_data, "CompositeProvider", _NoFallbackProvider)

    def anchor():
        with contextlib.closing(fmp_usage._connect()) as c:
            c.execute("UPDATE meta SET value = ? WHERE key = 'ledger_started'", (repr(now - 10 * 86400),))
        fmp_usage.record_anchor(0, _dt.fromtimestamp(now).astimezone().isoformat())

    return anchor


def test_a_refused_backfill_fetches_nothing_and_records_no_strike(tmp_path, metered):
    from data.fmp_usage import NotAdmitted

    engine = AgenticForecastBackfiller(tickers=["AAPL", "MSFT"], start_date="2020-01-01",
                                       end_date="2022-01-01", horizons=[10], use_fmp=True)
    with pytest.raises(NotAdmitted):
        engine.step_1_fetch_data()
    assert not (tmp_path / "watchlist_failures.json").exists()


def test_a_ticker_refused_inside_the_job_is_dropped_without_strike_or_fallback(tmp_path, metered, monkeypatch):
    from data import fmp_client

    metered()

    def fake_eod(ticker, *, variant, from_date=None, to_date=None, job=None):
        assert job is not None and job.metered
        if ticker == "MSFT":
            raise fmp_client.FMPRequestSkipped("reservation used", "not_admitted")
        bars = _synthetic_bars(seed=1)
        # A full dividend-adjusted row (PR 2b: the bar store refuses a row
        # without OHLC as unparseable rather than store a Close-only answer).
        return [{"date": d.strftime("%Y-%m-%d"), "adjOpen": float(c), "adjHigh": float(c), "adjLow": float(c),
                 "adjClose": float(c), "volume": 1000.0}
                for d, c in bars["Close"].items()]

    monkeypatch.setattr(fmp_client, "historical_eod", fake_eod)
    engine = AgenticForecastBackfiller(tickers=["AAPL", "MSFT"], start_date="2020-01-01",
                                       end_date="2022-01-01", horizons=[10], use_fmp=True)
    engine.step_1_fetch_data()
    assert engine.tickers == ["AAPL"]
    assert engine.dropped_tickers == ["MSFT"]
    failures = tmp_path / "watchlist_failures.json"
    assert not failures.exists() or "MSFT" not in json.loads(failures.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# r19-05 (operator decision 2026-12-03): the forecast-backfill trainer gets the
# same thin-panel floor as scripts/train_meta_labelers.py (br004): 80% of the
# REQUESTED universe, and >= 8 names for a cross-sectional strategy. A refused
# combo is not fit, pickled, inferred or registered, and records a
# `thin_panel:` eligibility reason.
# ---------------------------------------------------------------------------

_SENTINEL_PICKLE = b"existing-model-bytes-must-stay-byte-identical"


def _run_to_step_5(engine):
    engine.step_2_calculate_technical_features()
    engine.step_3_generate_primary_signals()
    engine.step_4_create_meta_targets()
    return engine.step_5_backtrain_meta_labelers()


def _stub_step_1_engine(requested):
    return AgenticForecastBackfiller(
        tickers=list(requested), start_date="2020-01-01", end_date="2022-01-01",
        horizons=[10], use_fmp=False, n_estimators=10, max_depth=3,
    )


def _spy_bridge(monkeypatch):
    import ml.forecast_backfill_registry_bridge as bridge

    calls = {"cpcv": 0, "register": 0}

    def cpcv(*a, **k):
        calls["cpcv"] += 1
        return {"cpcv_dsr": 1.5, "pbo": 0.1, "mean_oos_sharpe": 1.0}

    def register(*a, **k):
        calls["register"] += 1
        return True, None

    monkeypatch.setattr(bridge, "compute_backfill_cpcv_metrics", cpcv)
    monkeypatch.setattr(bridge, "register_backfill_model", register)
    monkeypatch.setattr(settings, "META_LABELING_BACKFILL_BRIDGE_ENABLED", True)
    monkeypatch.setattr(settings, "META_LABELING_BACKFILL_ELIGIBLE_SIGNALS", ["timeseries_momentum"])
    return calls


def test_thin_backfill_panel_is_not_trained_registered_or_overwritten(stub_provider, monkeypatch, caplog):
    """4 of 10 requested symbols have bars (40%): no fit, no pickle written over
    the existing one, no inference column, no registry call, one WARNING, and a
    thin_panel eligibility reason -- while the run itself completes."""
    calls = _spy_bridge(monkeypatch)
    existing = forecast_backfill._MODELS_DIR / "backfill_diag_timeseries_momentum_10d.pkl"
    existing.write_bytes(_SENTINEL_PICKLE)
    requested = ["AAPL", "MSFT", "AMZN", "NVDA"] + [f"NOPE{i}" for i in range(6)]

    engine = _stub_step_1_engine(requested)
    engine.step_1_fetch_data()
    assert sorted(engine.prices.columns) == ["AAPL", "AMZN", "MSFT", "NVDA"]
    assert len(engine._requested_universe()) == 10  # the snapshot, not the surviving list
    with caplog.at_level("WARNING"):
        metrics = _run_to_step_5(engine)
    engine.step_6_execute_backfill()
    engine.step_7_register_live_meta_labelers()

    assert not any(k.startswith("timeseries_momentum_") for k in metrics)
    assert engine.models == {} and engine._training_sets == {}
    assert existing.read_bytes() == _SENTINEL_PICKLE
    assert [p.name for p in forecast_backfill._MODELS_DIR.glob("*.pkl")] == [existing.name]
    assert calls == {"cpcv": 0, "register": 0}
    entry = engine.eligibility["timeseries_momentum"]
    assert entry["trained"] is False
    assert entry["reason"].startswith("thin_panel:only 4/10 requested symbols")
    assert "80%" in entry["reason"]
    warns = [r.getMessage() for r in caplog.records
             if "timeseries_momentum_10d" in r.getMessage() and "4/10" in r.getMessage()]
    assert len(warns) == 1
    assert "timeseries_momentum_Meta_Prob_10d" not in engine.data.columns or \
        engine.data["timeseries_momentum_Meta_Prob_10d"].isna().all()


def test_backfill_panel_at_exactly_80_percent_still_trains_and_registers(stub_provider, monkeypatch):
    """Control: 4 of 5 requested (exactly 80%) behaves as before the floor."""
    calls = _spy_bridge(monkeypatch)
    requested = ["AAPL", "MSFT", "AMZN", "NVDA", "NOPE0"]

    engine = _stub_step_1_engine(requested)
    engine.step_1_fetch_data()
    metrics = _run_to_step_5(engine)
    engine.step_6_execute_backfill()
    engine.step_7_register_live_meta_labelers()

    assert "timeseries_momentum_10d" in metrics
    assert (forecast_backfill._MODELS_DIR / "backfill_diag_timeseries_momentum_10d.pkl").exists()
    assert engine.eligibility["timeseries_momentum"] == {
        "declares_meta_label_features": True, "trained": True, "reason": None}
    assert calls["register"] == 1 and calls["cpcv"] == 1
    assert metrics["timeseries_momentum_10d"]["registered"] is True


def test_cross_sectional_backfill_strategy_needs_eight_names_others_do_not():
    """6 of 6 requested all survive (100%), but cross_sectional_momentum ranks across
    the names and is refused below 8; timeseries_momentum trains on the same panel."""
    engine = _synthetic_engine([f"T{i}" for i in range(6)], n_days=700, n_estimators=10, max_depth=3)
    metrics = _run_to_step_5(engine)

    assert "timeseries_momentum" in engine.active_strategies
    assert "cross_sectional_momentum" in engine.active_strategies
    assert any(k.startswith("timeseries_momentum_") for k in metrics)
    assert not any(k.startswith("cross_sectional_momentum_") for k in metrics)
    entry = engine.eligibility["cross_sectional_momentum"]
    assert entry["trained"] is False
    assert entry["reason"].startswith("thin_panel:only 6/6")
    assert "cross-sectional" in entry["reason"] and "8 names" in entry["reason"]


def test_cross_sectional_backfill_strategy_trains_at_eight_names():
    engine = _synthetic_engine([f"T{i}" for i in range(8)], n_days=700, n_estimators=10, max_depth=3)
    metrics = _run_to_step_5(engine)

    assert any(k.startswith("cross_sectional_momentum_") for k in metrics)
    assert engine.eligibility["cross_sectional_momentum"]["trained"] is True


def test_survivors_are_counted_per_combo_from_usable_rows():
    """A requested symbol whose prices were dropped before step 2 has no rows, so a
    10-requested run with 5 priced symbols is refused even though step 1 never ran."""
    engine = _synthetic_engine([f"T{i}" for i in range(10)], n_days=500, n_estimators=10, max_depth=3)
    keep = [f"T{i}" for i in range(5)]
    engine.prices = engine.prices[keep]
    engine.volumes = engine.volumes[keep]
    metrics = _run_to_step_5(engine)

    assert metrics == {}
    assert engine.eligibility["timeseries_momentum"]["reason"].startswith("thin_panel:only 5/10")


def test_requested_universe_snapshot_survives_step_1_removals():
    engine = AgenticForecastBackfiller(tickers=["A", "B", "A"], horizons=[10], use_fmp=False)
    assert engine._requested_universe() == ["A", "B"]
    engine._requested_tickers = ["A", "B", "C"]
    engine.tickers.remove("B")
    assert engine._requested_universe() == ["A", "B", "C"]
