"""
tests/test_strategy_eval_step_phase_timings.py
==============================================
StrategyEvalStep's phase timer (``_StrategyPhaseClock`` +
``_strategy_phase_timed``) is measurement only, like ProcessingStep's
(``tests/test_processing_step_phase_timings.py``):

* exactly one ``Strategy phases`` INFO line per cycle, naming every main
  bucket, with the feed sub-spans in a separate ``| feeds:`` segment;
* the step's ``dashboard_df`` is bit-identical with the real clock and with a
  no-op clock, and no per-symbol log line is added;
* a failing log call, a failing ``perf_counter`` or a failing clock never
  breaks the step (CONSTRAINT #6);
* a phase that raises propagates its own exception unchanged, and the one
  line still logs the phases that finished (partial timings), omitting the
  ones that never ran (CONSTRAINT #4: no fabricated 0.00s).

The step is driven end to end on the same hermetic 4-symbol cycle as
``tests/test_production_steps_edge_ratio_missing_is_nan.py`` (synthetic
cycle: no durable writes).
"""
from __future__ import annotations

import re
import time

import pandas as pd
import pytest

import pipeline.production_steps as ps
from pipeline.production_steps import _PhaseClock, _StrategyPhaseClock
from tests.test_production_steps_edge_ratio_missing_is_nan import _ctx

MAIN = _StrategyPhaseClock.PHASES
FEEDS = _StrategyPhaseClock.FEED_PHASES


def _real_telemetry():
    """The logger ``ps.telemetry`` forwards to; patch THIS, never the proxy
    (see tests/test_processing_step_phase_timings.py::_real_telemetry)."""
    import main_orchestrator
    return main_orchestrator.telemetry


class _NoopClock:
    """The step with no timer at all: same interface, records nothing."""

    PHASES = MAIN
    FEED_PHASES = FEEDS

    def __init__(self):
        self.n_scored = None

    def start(self, name):
        pass

    def stop(self, name):
        pass

    def close_open(self):
        pass

    def log(self, wall_s):
        pass

    def __call__(self, name):
        class _Span:
            def __enter__(self_inner):
                return None

            def __exit__(self_inner, *exc):
                return False
        return _Span()


def _capture(monkeypatch):
    """Capture every formatted telemetry INFO message."""
    seen = []
    monkeypatch.setattr(_real_telemetry(), "info",
                        lambda msg, *a, **k: seen.append(msg % a if a else msg))
    return seen


def _run(monkeypatch, *, clock_cls=None, before_step=None):
    if clock_cls is not None:
        monkeypatch.setattr(ps, "_StrategyPhaseClock", clock_cls)
    ctx = _ctx()
    if before_step is not None:  # patches that must not touch the fixture's ProcessingStep
        before_step()
    ps.StrategyEvalStep().run(ctx)
    return ctx.dashboard_df.sort_values("Symbol").reset_index(drop=True)


def _phase_lines(seen):
    return [m for m in seen if m.startswith("Strategy phases")]


class TestStrategyPhaseLine:
    def test_one_line_naming_every_main_bucket(self, monkeypatch):
        seen = _capture(monkeypatch)
        _run(monkeypatch)
        lines = _phase_lines(seen)
        assert len(lines) == 1
        line = lines[0]
        assert re.match(
            r"Strategy phases \(3 symbols scored, step wall=\d+\.\d\ds; seconds, serial\): ",
            line,
        ), line
        main_part, _, feeds_part = line.partition(" | feeds: ")
        # This cycle is synthetic, so the PIT snapshot is skipped (not run):
        # its bucket is omitted rather than shown as 0.00s (CONSTRAINT #4).
        ran = [name for name in MAIN if name != "pit_snapshot"]
        for name in ran:
            assert f"{name}=" in main_part, name
        assert "pit_snapshot=" not in main_part
        # Buckets come in the documented order.
        positions = [main_part.index(f"{name}=") for name in ran]
        assert positions == sorted(positions)
        # The nested feed spans are a separate segment, in order.
        for name in FEEDS:
            assert f"{name}=" in feeds_part
        fpos = [feeds_part.index(f"{name}=") for name in FEEDS]
        assert fpos == sorted(fpos)
        assert all(f"{name}=" not in main_part for name in FEEDS)

    def test_pit_snapshot_bucket_present_when_the_snapshot_is_captured(self, monkeypatch):
        from ml.data.store import PITFeatureStore
        written = []
        monkeypatch.setattr(PITFeatureStore, "write",
                            lambda self, as_of, feat: written.append(as_of))
        monkeypatch.setattr(ps.settings, "PIT_CAPTURE_ENABLED", True)
        monkeypatch.setattr(ps, "is_cycle_synthetic", lambda ctx: False)
        seen = _capture(monkeypatch)
        _run(monkeypatch)
        (line,) = _phase_lines(seen)
        assert written, "the PIT snapshot was not captured; the fixture did not reach it"
        assert "pit_snapshot=" in line.partition(" | feeds: ")[0]

    def test_dashboard_bit_identical_with_and_without_the_clock(self, monkeypatch):
        with monkeypatch.context() as m:
            baseline = _run(m, clock_cls=_NoopClock)
        timed = _run(monkeypatch)
        pd.testing.assert_frame_equal(timed, baseline, check_exact=True)

    def test_no_per_symbol_log_lines_added(self, monkeypatch):
        with monkeypatch.context() as m:
            base_seen = _capture(m)
            _run(m, clock_cls=_NoopClock)
        seen = _capture(monkeypatch)
        _run(monkeypatch)
        # Everything else logged is the same; the one extra line is the summary.
        assert len(seen) == len(base_seen) + 1
        def _norm(lines):  # the fixture's own Processing line carries wall times
            return [re.sub(r"\d+\.\d\ds", "Ns", m) for m in lines
                    if not m.startswith("Strategy phases")]
        assert _norm(seen) == _norm(base_seen)


class TestMeasurementNeverBreaksTheStep:
    def test_log_failure_never_breaks_the_step(self, monkeypatch):
        def _boom(self, wall_s):
            raise RuntimeError("log sink down")
        monkeypatch.setattr(_StrategyPhaseClock, "log", _boom)
        df = _run(monkeypatch)
        assert set(df["Symbol"]) == {"UPT", "DNT", "FLT", "ZRO"}

    def test_telemetry_failure_on_the_line_never_breaks_the_step(self, monkeypatch):
        def _boom(msg, *a, **k):
            if str(msg).startswith("Strategy phases"):
                raise RuntimeError("log sink down")
        monkeypatch.setattr(_real_telemetry(), "info", _boom)
        df = _run(monkeypatch)
        assert len(df) == 4

    def test_perf_counter_failure_never_breaks_the_step(self, monkeypatch):
        class _RaisingTime:
            def __getattr__(self, name):
                return getattr(time, name)

            @staticmethod
            def perf_counter():
                raise OSError("no clock")

        seen = _capture(monkeypatch)
        df = _run(monkeypatch,
                  before_step=lambda: monkeypatch.setattr(ps, "time", _RaisingTime()))
        assert len(df) == 4
        # No timings could be taken: the line says so by omission, not 0.00s.
        for line in _phase_lines(seen):
            assert "paper_features=" not in line

    def test_clock_start_stop_swallow_a_bad_perf_counter(self, monkeypatch):
        # Spans are plain `with` blocks; what is pinned here is that
        # start/stop swallow a bad perf_counter themselves.
        clock = _StrategyPhaseClock()

        class _RaisingTime:
            def __getattr__(self, name):
                return getattr(time, name)

            @staticmethod
            def perf_counter():
                raise OSError("no clock")

        monkeypatch.setattr(ps, "time", _RaisingTime())
        clock.start("feeds")
        clock.stop("feeds")
        with clock("per_symbol"):
            pass
        assert clock.seconds == {}


class TestFailureInsideAPhase:
    def test_phase_exception_propagates_unchanged_and_partial_timings_log(self, monkeypatch):
        seen = _capture(monkeypatch)

        def _boom(df):
            raise RuntimeError("econ feed exploded")
        monkeypatch.setattr(ps, "_apply_fmp_econ_calendar", _boom)

        with pytest.raises(RuntimeError, match="econ feed exploded"):
            ps.StrategyEvalStep().run(_ctx())

        lines = _phase_lines(seen)
        assert len(lines) == 1
        line = lines[0]
        assert "symbols scored n/a" in line
        for done in ("paper_features", "pre_compute", "feeds", "fmp_econ", "sector_heat"):
            assert f"{done}=" in line
        # Phases after the failure never ran: omitted, never a fabricated 0.00s.
        for never in ("scoring_setup", "aggregate", "per_symbol", "post", "attention"):
            assert f"{never}=" not in line

    def test_same_exception_with_a_noop_clock(self, monkeypatch):
        def _boom(df):
            raise RuntimeError("econ feed exploded")
        monkeypatch.setattr(ps, "_apply_fmp_econ_calendar", _boom)
        monkeypatch.setattr(ps, "_StrategyPhaseClock", _NoopClock)
        with pytest.raises(RuntimeError, match="econ feed exploded"):
            ps.StrategyEvalStep().run(_ctx())


class TestStrategyPhaseClock:
    def test_log_omits_phases_that_never_ran(self, monkeypatch):
        seen = _capture(monkeypatch)
        clock = _StrategyPhaseClock()
        clock.seconds.update({"feeds": 1.25, "sector_heat": 0.5, "per_symbol": 2.0})
        clock.n_scored = 7
        clock.log(3.5)
        assert seen == [
            "Strategy phases (7 symbols scored, step wall=3.50s; seconds, serial): "
            "feeds=1.25s per_symbol=2.00s | feeds: sector_heat=0.50s"
        ]

    def test_log_without_feed_spans_has_no_feeds_segment(self, monkeypatch):
        seen = _capture(monkeypatch)
        clock = _StrategyPhaseClock()
        clock.seconds["post"] = 0.1
        clock.log(0.2)
        assert seen == [
            "Strategy phases (symbols scored n/a, step wall=0.20s; seconds, serial): post=0.10s"
        ]
        assert " | feeds:" not in seen[0]

    def test_spans_accumulate_and_close_open_records_open_spans(self):
        clock = _StrategyPhaseClock()
        for _ in range(3):
            with clock("scoring_setup"):
                pass
        clock.start("feeds")
        clock.close_open()
        clock.stop("never_started")  # no-op, no KeyError
        assert set(clock.seconds) == {"scoring_setup", "feeds"}
        assert clock._t0 == {}

    def test_span_records_time_and_reraises(self):
        clock = _StrategyPhaseClock()
        with pytest.raises(ValueError):
            with clock("aggregate"):
                raise ValueError("phase failed")
        assert "aggregate" in clock.seconds

    def test_processing_clock_is_unchanged(self):
        assert _PhaseClock.PHASES == (
            "macro_regime", "technical", "fund_dtos", "fundamental",
            "compile_dashboard", "trend_vol_columns",
        )
        assert issubclass(_StrategyPhaseClock, _PhaseClock)
        assert _StrategyPhaseClock.PHASES != _PhaseClock.PHASES
