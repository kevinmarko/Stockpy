"""data/bars_window.py: the served bar window never drops below the 450-day floor.

A 400-calendar-day ``BARS_BACKFILL_DAYS`` held 274 of the 275 closes the 12-1m
cross-sectional momentum needs on Monday mornings (2026-12-07, 12-14, 12-21), so
the rank vanished for nearly every symbol and ratings flipped until the open
(docs/known_issues/xsec_momentum_short_bar_window_2026_12.md).
"""
from __future__ import annotations

import logging

import numpy as np
import pandas as pd
import pytest

from data import bars_window
from data.bars_window import MIN_SERVING_LOOKBACK_DAYS, XSEC_REQUIRED_BARS, serving_lookback_days
from settings import settings


def _frame(n_closes: int, seed: int = 0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range(end="2026-12-18", periods=n_closes)
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, n_closes)))
    return pd.DataFrame({"Open": close, "High": close, "Low": close, "Close": close,
                         "Volume": 1_000}, index=idx)


class TestServingLookbackDays:
    def test_floor_applies_below_450(self):
        assert serving_lookback_days(400) == MIN_SERVING_LOOKBACK_DAYS == 450

    def test_a_longer_setting_passes_through(self):
        assert serving_lookback_days(504) == 504

    @pytest.mark.parametrize("bad", ["abc", None, -5])
    def test_unreadable_or_negative_serves_the_floor(self, monkeypatch, bad):
        if bad is None:
            monkeypatch.setattr(settings, "BARS_BACKFILL_DAYS", 0)
            assert serving_lookback_days() == 450
        else:
            assert serving_lookback_days(bad) == 450

    def test_reads_the_setting_by_default(self, monkeypatch):
        monkeypatch.setattr(settings, "BARS_BACKFILL_DAYS", 600)
        assert serving_lookback_days() == 600

    def test_the_floor_covers_the_xsec_requirement_with_margin(self):
        # 450 calendar days hold 307-312 NYSE sessions; 275 are required.
        assert XSEC_REQUIRED_BARS == 275
        sessions = len(pd.bdate_range(end="2027-01-04", periods=450, freq="D")
                       .to_series().pipe(lambda s: s[s.dt.weekday < 5]))
        assert sessions - 12 > XSEC_REQUIRED_BARS  # minus a year's worth of holidays


class TestPipelineAndAdvisoryServeOneWindow:
    @pytest.mark.parametrize("configured,expected", [(400, 450), (504, 504)])
    def test_advisory_window_equals_the_pipeline_window(self, monkeypatch, configured, expected):
        from pipeline.advisory_inputs import _MIN_BARS_LOOKBACK_DAYS, advisory_bars_lookback_days

        monkeypatch.setattr(settings, "BARS_BACKFILL_DAYS", configured)
        assert _MIN_BARS_LOOKBACK_DAYS == MIN_SERVING_LOOKBACK_DAYS
        assert advisory_bars_lookback_days() == serving_lookback_days() == expected

    def test_fetch_technical_raw_cached_asks_the_store_for_the_floored_window(self, monkeypatch):
        import data.historical_store as hs
        import data.market_data as md
        from data_engine import DataEngine

        seen = {}

        class _FakeStore:
            def __init__(self, *a, **k):
                pass

            def get_bars_bulk(self, tickers, *, lookback_days, provider=None, sink=None):
                seen["lookback_days"] = lookback_days
                return {t: _frame(300) for t in tickers}

        monkeypatch.setattr(settings, "HISTORICAL_STORE_ENABLED", True)
        monkeypatch.setattr(settings, "BARS_BACKFILL_DAYS", 400)
        monkeypatch.setattr(hs, "HistoricalStore", _FakeStore)
        monkeypatch.setattr(md, "get_provider", lambda: object())
        out = DataEngine.fetch_technical_raw_cached(object.__new__(DataEngine), ["AAA", "BBB"])
        assert seen["lookback_days"] == 450
        assert set(out) == {"AAA", "BBB"}

    def test_pit_hmm_mirrors_the_served_window(self, monkeypatch):
        from validation.pit_hmm_regime import PitHmmConfig

        monkeypatch.setattr(settings, "BARS_BACKFILL_DAYS", 400)
        assert PitHmmConfig.from_settings().window_calendar_days == 450


class TestXsecCoverageWarning:
    def test_the_274_vs_275_edge(self):
        from pipeline.production_steps import _compute_xsec_momentum

        short, _ = _compute_xsec_momentum({"A": _frame(274)})
        enough, _ = _compute_xsec_momentum({"A": _frame(275)})
        assert short == {} and set(enough) == {"A"}

    def test_a_collapse_is_a_warning_naming_the_cause(self, caplog):
        from pipeline.production_steps import _compute_xsec_momentum, _warn_if_xsec_coverage_collapsed

        frames = {f"S{i}": _frame(274, i) for i in range(30)}
        frames.update({"RS": _frame(276, 99), "NSC": _frame(276, 98)})
        ranked, _ = _compute_xsec_momentum(frames)
        assert len(ranked) == 2
        with caplog.at_level(logging.WARNING):
            msg = _warn_if_xsec_coverage_collapsed(frames, ranked)
        assert msg is not None
        assert "ranked only 2 of 32" in msg and "needs 275" in msg and "median symbol has 274" in msg

    def test_full_coverage_is_silent(self):
        from pipeline.production_steps import _compute_xsec_momentum, _warn_if_xsec_coverage_collapsed

        frames = {f"S{i}": _frame(300, i) for i in range(30)}
        ranked, _ = _compute_xsec_momentum(frames)
        assert _warn_if_xsec_coverage_collapsed(frames, ranked) is None

    def test_a_small_universe_is_not_judged(self):
        from pipeline.production_steps import _warn_if_xsec_coverage_collapsed

        frames = {f"S{i}": _frame(100, i) for i in range(5)}
        assert _warn_if_xsec_coverage_collapsed(frames, {}) is None

    def test_never_raises(self):
        from pipeline.production_steps import _warn_if_xsec_coverage_collapsed

        assert _warn_if_xsec_coverage_collapsed({"x": "not a frame"}, None) is None


def test_module_is_dependency_light():
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(bars_window))
    top = {n.names[0].name.split(".")[0] if isinstance(n, ast.Import) else (n.module or "").split(".")[0]
           for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))}
    assert top <= {"__future__", "typing"}
