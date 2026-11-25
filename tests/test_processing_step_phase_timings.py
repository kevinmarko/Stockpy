"""
tests/test_processing_step_phase_timings.py
===========================================
ProcessingStep's phase timer (2026-11-25 daemon-cycle speed wave,
``.claude/perf_daemon_cycle_2026_11_notes.md`` §4) is measurement only:

* the step's ``dashboard_df`` and ``fund_dtos`` are identical to what the
  pre-timer sequence of ProcessingEngine calls produces;
* one ``Processing phases`` INFO line names every phase;
* a failing log call never breaks the step (CONSTRAINT #6), and a phase
  that raises still propagates its own exception.
"""
from __future__ import annotations

import pandas as pd
import pytest

from main_orchestrator import BENCHMARK_SYMBOLS, FundamentalDataDTO, ProcessingEngine
import pipeline.production_steps as ps
from pipeline.production_steps import (
    ProcessingStep,
    _PhaseClock,
    _apply_trend_vol_columns,
    _drop_benchmark_only_rows,
)
from tests.test_production_steps_fund_dtos_dead_letter import VALID_INFO, _make_ctx, _ohlcv


def _real_telemetry():
    """The logger ``ps.telemetry`` forwards to. Patch THIS, never the proxy:
    ``monkeypatch.setattr(ps.telemetry, "info", ...)`` reads the attribute
    through ``TelemetryProxy.__getattr__`` and, on undo, writes that bound
    method back as an instance attribute of the proxy. The proxy then stops
    forwarding ``info`` for the rest of the worker, and a later test that
    patches ``main_orchestrator.telemetry.info``
    (``test_production_steps_input_coverage.py``) sees nothing."""
    import main_orchestrator
    return main_orchestrator.telemetry


def _inputs():
    tech_raw = {
        "AAA": _ohlcv(300, 1),
        "BBB": _ohlcv(300, 2, start=50.0),
        "SPY": _ohlcv(300, 3, start=400.0),
    }
    fund_raw = {
        "AAA": {"info": dict(VALID_INFO)},
        "BBB": {"info": dict(VALID_INFO, shortName="Beta Co", trailingPE=12.0)},
    }
    return tech_raw, fund_raw


def _reference_dashboard(ctx) -> pd.DataFrame:
    """The step's body before the timer, call for call."""
    pe = ProcessingEngine()
    regime = pe.process_macro_regime(ctx.macro_dto)
    tech = pe.calculate_technical_metrics(ctx.tech_raw, transactions_df=None)
    fund_dtos = {
        t: FundamentalDataDTO.from_raw_dict(t, d["info"], dividends=d.get("dividends"))
        for t, d in ctx.fund_raw.items()
    }
    vol = {t: m.get("Realized_Vol_60D", float("nan")) for t, m in tech.items()}
    fund = pe.calculate_fundamental_metrics(fund_dtos, realized_vol_60d_map=vol)
    df = pe.compile_dashboard(tech, fund, regime)
    df = _drop_benchmark_only_rows(df, ctx.symbols, BENCHMARK_SYMBOLS)
    _apply_trend_vol_columns(df, ctx.context_extras.get("trend_vol_indicators", {}))
    return df


@pytest.fixture(autouse=True)
def _offline_fundamentals(disable_historical_store):
    yield


def _sorted(df: pd.DataFrame) -> pd.DataFrame:
    return df.sort_values("Symbol").reset_index(drop=True)


class TestProcessingPhaseTimer:
    def test_dashboard_identical_to_untimed_sequence(self):
        tech_raw, fund_raw = _inputs()
        ctx = _make_ctx(fund_raw, tech_raw)
        ctx.symbols = ["AAA", "BBB"]
        ref_tech, ref_fund = _inputs()
        ref_ctx = _make_ctx(ref_fund, ref_tech)
        ref_ctx.symbols = ["AAA", "BBB"]

        ProcessingStep().run(ctx)
        expected = _reference_dashboard(ref_ctx)

        pd.testing.assert_frame_equal(_sorted(ctx.dashboard_df), _sorted(expected),
                                      check_exact=True)
        assert sorted(ctx.context_extras["fund_dtos"]) == ["AAA", "BBB"]

    def test_logs_one_line_with_every_phase(self, monkeypatch):
        seen = []
        monkeypatch.setattr(_real_telemetry(), "info",
                            lambda msg, *a, **k: seen.append(msg % a if a else msg))
        tech_raw, fund_raw = _inputs()
        ctx = _make_ctx(fund_raw, tech_raw)
        ctx.symbols = ["AAA", "BBB"]
        ProcessingStep().run(ctx)

        lines = [m for m in seen if m.startswith("Processing phases")]
        assert len(lines) == 1
        assert "3 tech frames, 2 fundamentals DTOs" in lines[0]
        for name in _PhaseClock.PHASES:
            assert f"{name}=" in lines[0]

    def test_log_failure_never_breaks_the_step(self, monkeypatch):
        def _boom(msg, *a, **k):
            if str(msg).startswith("Processing phases"):
                raise RuntimeError("log sink down")
        monkeypatch.setattr(_real_telemetry(), "info", _boom)
        tech_raw, fund_raw = _inputs()
        ctx = _make_ctx(fund_raw, tech_raw)
        ctx.symbols = ["AAA", "BBB"]
        ProcessingStep().run(ctx)  # must not raise
        assert set(ctx.dashboard_df["Symbol"]) == {"AAA", "BBB"}


class TestPhaseClock:
    def test_span_records_time_and_reraises(self):
        clock = _PhaseClock()
        with pytest.raises(ValueError):
            with clock("technical"):
                raise ValueError("phase failed")
        assert clock.seconds["technical"] >= 0.0

    def test_spans_accumulate(self):
        clock = _PhaseClock()
        for _ in range(3):
            with clock("fundamental"):
                pass
        clock.start("fund_dtos")
        clock.stop("fund_dtos")
        clock.stop("never_started")  # no-op, no KeyError
        assert set(clock.seconds) == {"fundamental", "fund_dtos"}

    def test_log_formats_missing_phases_as_zero(self, monkeypatch):
        seen = []
        monkeypatch.setattr(_real_telemetry(), "info",
                            lambda msg, *a, **k: seen.append(msg % a))
        _PhaseClock().log(1.5, 2, 1)  # nothing timed: still one well-formed line
        assert seen == [
            "Processing phases (2 tech frames, 1 fundamentals DTOs, step wall=1.50s): "
            + " ".join(f"{k}=0.00s" for k in _PhaseClock.PHASES)
        ]
