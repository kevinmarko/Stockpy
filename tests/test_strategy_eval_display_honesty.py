"""tests/test_strategy_eval_display_honesty.py

Phase 0 item 4 of ``.claude/scoring_parity_and_input_defaults_implementation_plan.md``:
display columns are NaN (-> JSON null) when uncomputable instead of a
fabricated 0.0, with every trading decision unchanged.

* Unscored tickers: ``Kelly Target``, ``eps_trailing``, ``book_value``,
  ``graham_number`` NaN. The order path never sizes them (Action Signal ""),
  pinned against ``main_orchestrator._execute_broker_orders`` with the paper
  probe on.
* Robinhood Shares / Avg Cost / Dividends: NaN when there was no account
  snapshot (``robinhood_positions is None``), 0.0 only for a measured
  "no position" (``{}``), real values for a held position.
* Brinson-Fachler: the invented benchmark (every sector "returned 2%" at equal
  weight) is gone; attribution is reported unavailable (BF_* NaN).
* Portfolio_Heat: NaN when uncomputable; the heat halt treats NaN exactly as
  before (no halt) and still fires above the limit.
"""
from __future__ import annotations

import asyncio
import json
import math

import numpy as np
import pandas as pd
import pytest

import pipeline.production_steps as ps
from dto_models import RobinhoodPositionDTO
from tests.test_production_steps_input_coverage import _SYMS, _ctx

NAN = float("nan")


def _run_step(monkeypatch, *, robinhood_positions="absent", evaluator=None):
    ctx = _ctx()
    if robinhood_positions != "absent":
        ctx.context_extras["robinhood_positions"] = robinhood_positions
    if evaluator is not None:
        ctx.engine_context.evaluation_engine = evaluator
    ps.StrategyEvalStep().run(ctx)
    return ctx.dashboard_df.set_index("Symbol").sort_index()


_RH_COLS = ["Robinhood Shares", "Robinhood Avg Cost", "Robinhood Dividends"]


class TestUnscoredAndRobinhoodColumns:
    def test_unscored_ticker_sizing_and_fundamentals_are_nan(self, monkeypatch):
        df = _run_step(monkeypatch, robinhood_positions={})
        zro = df.loc["ZRO"]  # price 0 -> never scored
        assert zro["Action Signal"] == ""
        for col in ("Kelly Target", "eps_trailing", "book_value", "graham_number"):
            assert math.isnan(zro[col]), col
        # Scored rows keep real numbers.
        scored = df.drop("ZRO")
        assert scored["Kelly Target"].notna().all()
        assert scored["eps_trailing"].notna().all()

    def test_no_account_snapshot_means_unknown_not_zero_holdings(self, monkeypatch):
        df = _run_step(monkeypatch, robinhood_positions=None)
        for col in _RH_COLS:
            assert df[col].isna().all(), col
        assert (df["Robinhood Advice"].drop("ZRO") == "N/A").all()

    def test_measured_empty_account_is_zero(self, monkeypatch):
        df = _run_step(monkeypatch, robinhood_positions={})
        for col in _RH_COLS:
            assert (df[col] == 0.0).all(), col

    def test_held_position_is_real_and_unknown_never_leaks_into_decisions(self, monkeypatch):
        held = {"UPT": RobinhoodPositionDTO(ticker="UPT", shares=7.0, average_cost=90.0,
                                            total_dividends=1.5)}
        df_held = _run_step(monkeypatch, robinhood_positions=held)
        assert df_held.loc["UPT", "Robinhood Shares"] == 7.0
        assert df_held.loc["UPT", "Robinhood Avg Cost"] == 90.0
        assert df_held.loc["FLT", "Robinhood Shares"] == 0.0
        # Unknown vs measured-empty: identical decisions (the holdings-aware
        # overlay gets rh_position=None either way).
        decision = ["Action Signal", "Advice", "Kelly Target", "Score", "buyRange", "sellRange"]
        unknown = _run_step(monkeypatch, robinhood_positions=None)[decision]
        empty = _run_step(monkeypatch, robinhood_positions={})[decision]
        pd.testing.assert_frame_equal(unknown, empty)

    def test_held_position_with_unknown_cost_is_nan_not_zero(self, monkeypatch):
        """A held position whose average cost and dividend total are unknown
        (``None`` from the account snapshot) shows NaN Avg Cost / Dividends,
        never a fabricated 0.0, a real share count, and advice that states no
        return. Every decision column matches the known-cost case."""
        unknown = {"UPT": RobinhoodPositionDTO(ticker="UPT", shares=7.0, average_cost=None,
                                               total_dividends=None)}
        known = {"UPT": RobinhoodPositionDTO(ticker="UPT", shares=7.0, average_cost=90.0,
                                             total_dividends=1.5)}
        df_u = _run_step(monkeypatch, robinhood_positions=unknown)
        assert df_u.loc["UPT", "Robinhood Shares"] == 7.0
        assert math.isnan(df_u.loc["UPT", "Robinhood Avg Cost"])
        assert math.isnan(df_u.loc["UPT", "Robinhood Dividends"])
        advice = df_u.loc["UPT", "Robinhood Advice"]
        assert "unknown" in advice.lower() and "%" not in advice
        decision = ["Action Signal", "Advice", "Kelly Target", "Score", "buyRange", "sellRange"]
        df_k = _run_step(monkeypatch, robinhood_positions=known)
        pd.testing.assert_frame_equal(df_u[decision], df_k[decision])

    def test_snapshot_rows_are_null_and_held_set_unchanged(self, monkeypatch, tmp_path):
        import main_orchestrator as mo
        from settings import settings
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{tmp_path / 'r.db'}")
        df = _run_step(monkeypatch, robinhood_positions=None).reset_index()
        mo._write_state_snapshot({}, df, list(_SYMS))
        snap = json.loads((tmp_path / "state_snapshot.json").read_text(encoding="utf-8"))
        zro = next(s for s in snap["signals"] if s["symbol"] == "ZRO")
        assert zro["kelly_target"] is None
        assert all(s["shares"] is None for s in snap["signals"])  # unknown, not 0
        assert snap["holdings"] == []  # same held set as a 0.0 holding


class TestOrdersIgnoreUnscoredNanKelly:
    """The broker step reads Kelly Target as ``float(row.get(...) or 0.0)``.
    An unscored row has Action Signal "" (neither BUY nor an exit signal), so
    a NaN Kelly there is never read for sizing -- same as the old 0.0."""

    @pytest.mark.parametrize("kelly", [0.0, NAN], ids=["legacy_zero", "nan"])
    def test_unscored_row_never_ordered_even_with_probe_on(self, monkeypatch, kelly):
        import main_orchestrator
        from tests.test_execute_broker_orders import (
            MockBroker, _install_fmp_paper_stack, _make_ts_store,
        )
        broker = MockBroker(equity=100_000.0)
        _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(),
                                 market_open=True)
        monkeypatch.setattr(main_orchestrator.settings, "PAPER_PIPELINE_PROBE_WEIGHT", 0.01,
                            raising=False)
        df = pd.DataFrame([
            {"Symbol": "ZRO", "Action Signal": "", "Kelly Target": kelly, "Price": 10.0,
             "Regime_Multiplier": 1.0, "Meta_Label_Composite": 1.0},
            {"Symbol": "AGNC", "Action Signal": "BUY", "Kelly Target": 0.0, "Price": 10.0,
             "Kelly_Target_Post_Regime": 0.0, "Regime_Multiplier": 1.0, "GARCH_Vol": 0.25,
             "Meta_Label_Composite": 1.0},
        ])
        asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))
        # Only the scored zero-Kelly BUY is probe-sized; ZRO never.
        assert [o.symbol for o in broker.submitted] == ["AGNC"]

    def test_nan_kelly_comparisons_match_the_skip_branches(self):
        kelly = float(NAN or 0.0)  # what the broker step computes
        assert math.isnan(kelly)
        assert not (kelly > 0) and not (kelly <= 0)


class _RecordingEvaluator:
    """Records the benchmark StrategyEvalStep hands evaluate_portfolio and
    returns the frame with heat/BF uncomputable (columns absent)."""

    def __init__(self):
        self.benchmark = None

    def evaluate_portfolio(self, df, benchmark_df=None, data_provider=None, **_kw):
        self.benchmark = benchmark_df
        return df


class TestAttributionAndHeat:
    def test_no_fabricated_benchmark_and_nan_not_zero(self, monkeypatch):
        rec = _RecordingEvaluator()
        df = _run_step(monkeypatch, robinhood_positions={}, evaluator=rec)
        assert isinstance(rec.benchmark, pd.DataFrame) and rec.benchmark.empty
        for col in ("Portfolio_Heat", "BF_Allocation", "BF_Selection", "BF_Interaction"):
            assert df[col].isna().all(), col

    def test_real_evaluator_reports_bf_unavailable_without_benchmark(self):
        from evaluation_engine import EvaluationEngine
        df = pd.DataFrame({"Symbol": ["A", "B"], "sector": ["Tech", "Energy"],
                           "position_size": [100.0, 200.0], "stop_loss_pct": [0.02, 0.03],
                           "Relative_Strength": [0.1, -0.1]})
        out = EvaluationEngine().evaluate_portfolio(df, pd.DataFrame(), account_equity=1_000.0)
        for col in ("BF_Allocation", "BF_Selection", "BF_Interaction"):
            assert out[col].isna().all(), col
        # Heat is open risk over ACCOUNT equity (2026-11): (2 + 6) / 1000.
        assert out["Portfolio_Heat"].iloc[0] == pytest.approx((2.0 + 6.0) / 1_000.0, abs=1e-4)

    @staticmethod
    def _heat_df():
        return pd.DataFrame({"Symbol": ["A", "B"], "Action Signal": ["BUY", "STRONG BUY"],
                             "position_size": [100.0, 100.0], "stop_loss_pct": [0.1, 0.1]})

    def test_heat_halt_still_fires_above_limit(self):
        from evaluation_engine import EvaluationEngine
        # 20 / 200 equity = 0.10 > 0.06.
        out = EvaluationEngine(max_portfolio_heat=0.06).evaluate_portfolio(
            self._heat_df(), account_equity=200.0)
        assert (out["Action Signal"] == "AVOID (HEAT LIMIT)").all()

    def test_unknown_equity_with_holdings_is_unmeasured_and_does_not_halt(self):
        from evaluation_engine import EvaluationEngine
        out = EvaluationEngine(max_portfolio_heat=0.06).evaluate_portfolio(self._heat_df())
        assert out["Portfolio_Heat"].isna().all()
        assert out["Action Signal"].tolist() == ["BUY", "STRONG BUY"]

    def test_unmeasured_heat_is_nan_and_does_not_halt(self, monkeypatch):
        from evaluation_engine import EvaluationEngine
        ee = EvaluationEngine(max_portfolio_heat=0.06)
        monkeypatch.setattr(ee, "calculate_portfolio_heat", lambda _df, **_kw: float("nan"))
        out = ee.evaluate_portfolio(self._heat_df())
        assert out["Portfolio_Heat"].isna().all()
        # Same as before (nan > 0.06 was False; the later 0.0 fill also < 0.06).
        assert out["Action Signal"].tolist() == ["BUY", "STRONG BUY"]
        monkeypatch.setattr(ee, "calculate_portfolio_heat", lambda _df, **_kw: np.float64("nan"))
        assert ee.evaluate_portfolio(self._heat_df())["Action Signal"].tolist() == ["BUY", "STRONG BUY"]
