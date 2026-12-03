"""
tests/test_validation_pbo_basis.py — single-trial PBO is labeled, never shown
as a measurement (operator decision 2026-11-30).

Most STRATEGY_REGISTRY adapters run one trial through CPCV, so
``probability_of_backtest_overfitting`` records PBO = 0.0 by convention. The
gate keeps passing it (unchanged); every place PBO is shown or exported now
carries ``pbo_basis`` ("single_trial" | "cpcv" | None = unknown) and renders a
single-trial PBO as "unmeasured (single trial)" / "— (single trial)".
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from validation.pbo_basis import (
    PBO_BASIS_CPCV,
    PBO_BASIS_SINGLE_TRIAL,
    PBO_SINGLE_TRIAL_LABEL,
    format_pbo,
    pbo_basis,
    pbo_basis_of,
)


# ---------------------------------------------------------------------------
# The helper
# ---------------------------------------------------------------------------
class TestPboBasis:
    @pytest.mark.parametrize("n, expected", [
        (1, PBO_BASIS_SINGLE_TRIAL),
        (1.0, PBO_BASIS_SINGLE_TRIAL),
        (2, PBO_BASIS_CPCV),
        (24, PBO_BASIS_CPCV),
        ("3", PBO_BASIS_CPCV),
    ])
    def test_known_counts(self, n, expected):
        assert pbo_basis(n) == expected

    @pytest.mark.parametrize("n", [None, True, False, 0, -1, 1.5, float("nan"), float("inf"), "x", [1]])
    def test_unknown_is_none_never_guessed(self, n):
        assert pbo_basis(n) is None

    def test_record_prefers_explicit_then_n_trials_then_dsr_inputs(self):
        assert pbo_basis_of({"pbo_basis": "cpcv", "n_trials": 1}) == "cpcv"
        assert pbo_basis_of({"pbo_basis": "bogus", "n_trials": 1}) == "single_trial"
        assert pbo_basis_of({"n_trials": None, "dsr_inputs": {"n_trials": 1}}) == "single_trial"
        assert pbo_basis_of({"dsr_inputs": {"n_trials": 7}}) == "cpcv"
        assert pbo_basis_of({"pbo": 0.0}) is None
        assert pbo_basis_of(None) is None

    def test_format(self):
        assert format_pbo(0.0, "single_trial") == PBO_SINGLE_TRIAL_LABEL
        assert format_pbo(0.18, "cpcv") == "0.18"
        assert format_pbo(0.18, None) == "0.18"
        assert format_pbo(None, "cpcv") == "unavailable"
        assert format_pbo(float("nan"), None) == "unavailable"

    def test_module_is_a_stdlib_leaf(self):
        import ast

        src = Path("validation/pbo_basis.py").read_text(encoding="utf-8")
        roots = set()
        for node in ast.walk(ast.parse(src)):
            if isinstance(node, ast.Import):
                roots |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module:
                roots.add(node.module.split(".")[0])
        assert roots <= {"__future__", "math", "typing"}, roots


# ---------------------------------------------------------------------------
# Harness: summary JSON + HTML reports
# ---------------------------------------------------------------------------
def _report(n_trials: int, pbo: float):
    from validation.harness import ValidationReport

    return ValidationReport(
        name="PboBasisProbe", start_date="2020-01-01", end_date="2020-12-31",
        sharpe=0.8, sortino=1.0, calmar=1.0, max_dd=0.15, turnover=0.05,
        hit_rate=0.55, avg_trade_pct=0.01, dsr=0.97, pbo=pbo, bias_report={},
        walk_forward_60_40=0.5, walk_forward_70_30=0.5, walk_forward_80_20=0.5,
        distribution=np.array([0.1, 0.2, 0.3]), paths=[], n_trials=n_trials,
    )


def _harness(tmp_path):
    from execution.cost_model import TieredCostModel
    from validation.harness import StrategyValidationHarness

    return StrategyValidationHarness(
        strategy_fn=lambda *a, **kw: [], universe_fn=lambda d: [],
        cost_model=TieredCostModel(), reports_dir=str(tmp_path),
    )


class TestHarnessSummary:
    def test_single_trial_summary_is_labeled_and_gate_unchanged(self):
        report = _report(1, 0.0)
        summary = report.to_summary_dict()
        assert summary["pbo"] == 0.0           # the recorded convention value is kept
        assert summary["pbo_basis"] == "single_trial"
        # Gate behavior unchanged: the single-trial 0.0 still passes PBO < PBO_MAX.
        from validation.thresholds import PBO_MAX
        assert summary["pbo"] < PBO_MAX

    def test_multi_trial_summary_is_cpcv(self):
        summary = _report(10, 0.3).to_summary_dict()
        assert summary["pbo_basis"] == "cpcv"
        json.dumps(summary, allow_nan=False)

    @pytest.mark.parametrize("render", ["_render_html_report", "_render_cpcv_report"])
    def test_html_reports_render_single_trial_label(self, tmp_path, render):
        harness = _harness(tmp_path)
        getattr(harness, render)(_report(1, 0.0))
        html = "\n".join(p.read_text(encoding="utf-8") for p in Path(tmp_path).glob("*.html"))
        assert "(single trial)" in html
        assert "0.00%" not in html.split("Probability of Overfitting (PBO)")[1][:400]

    @pytest.mark.parametrize("render", ["_render_html_report", "_render_cpcv_report"])
    def test_html_reports_render_measured_pbo(self, tmp_path, render):
        harness = _harness(tmp_path)
        getattr(harness, render)(_report(10, 0.3))
        html = "\n".join(p.read_text(encoding="utf-8") for p in Path(tmp_path).glob("*.html"))
        assert "(single trial)" not in html
        assert "30.00%" in html


# ---------------------------------------------------------------------------
# Pilots read helpers (Strategy Health, headline, trend, report card)
# ---------------------------------------------------------------------------
def _write_summary(tmp_path: Path, sid: str, **fields) -> None:
    base = {"strategy_id": sid, "deployable": True, "pbo": 0.0, "dsr": 1.0,
            "sharpe": 0.9, "max_drawdown": 0.12, "report_date": "2026-11-30"}
    base.update(fields)
    (tmp_path / f"{sid}_validation_summary.json").write_text(json.dumps(base), encoding="utf-8")


class TestPilotsPayloads:
    def _pilot(self):
        from pilots.catalog import get_pilot

        pilot = get_pilot("trend-following")
        assert pilot is not None and pilot.validation_strategy_id
        return pilot

    def test_headline_single_trial(self, tmp_path):
        from pilots.performance import pilot_headline, pilot_performance

        pilot = self._pilot()
        _write_summary(tmp_path, pilot.validation_strategy_id, n_trials=1)
        headline = pilot_headline(pilot, reports_dir=str(tmp_path))
        assert headline["pbo"] == 0.0
        assert headline["pbo_basis"] == "single_trial"
        perf = pilot_performance(pilot, reports_dir=str(tmp_path))
        assert perf["metrics"]["pbo_basis"] == "single_trial"

    def test_headline_without_n_trials_is_unknown(self, tmp_path):
        from pilots.performance import pilot_headline

        pilot = self._pilot()
        _write_summary(tmp_path, pilot.validation_strategy_id)
        assert pilot_headline(pilot, reports_dir=str(tmp_path))["pbo_basis"] is None

    def test_strategy_health_single_trial_gate_still_passes(self, tmp_path):
        from pilots.strategy_health import pilot_strategy_health

        pilot = self._pilot()
        _write_summary(tmp_path, pilot.validation_strategy_id, n_trials=1)
        history = tmp_path / "history"
        history.mkdir()
        (history / f"{pilot.validation_strategy_id}_validation_history.jsonl").write_text(
            json.dumps({"report_date": "2026-11-29", "pbo": 0.0, "n_trials": 1}) + "\n"
            + json.dumps({"report_date": "2026-11-30", "pbo": 0.2, "n_trials": 6}) + "\n",
            encoding="utf-8",
        )
        payload = pilot_strategy_health(pilot, reports_dir=str(tmp_path), history_dir=str(history))
        assert payload["pbo_basis"] == "single_trial"
        pbo_gate = next(g for g in payload["gates"] if g["key"] == "pbo")
        assert pbo_gate["value"] == 0.0 and pbo_gate["passed"] is True  # gate unchanged
        assert [p["pbo_basis"] for p in payload["trend"]] == ["single_trial", "cpcv"]

    def test_validation_trend_rows(self, tmp_path):
        from pilots.validation_trend import _clean_snapshot_row, _trend_point

        assert _clean_snapshot_row({"strategy_id": "a", "pbo": 0.0, "n_trials": 1})["pbo_basis"] == "single_trial"
        assert _clean_snapshot_row({"strategy_id": "b", "pbo": 0.3, "n_trials": 9})["pbo_basis"] == "cpcv"
        assert _trend_point({"pbo": 0.0})["pbo_basis"] is None

    def test_history_store_row_derives_basis(self):
        from validation.validation_history_store import ValidationHistoryStore

        store = ValidationHistoryStore(db_url="sqlite:///:memory:")
        store.record_run({"strategy_id": "one", "deployable": True, "pbo": 0.0, "dsr": 1.0,
                          "sharpe": 0.9, "max_drawdown": 0.1, "n_trials": 1,
                          "report_date": "2026-11-30"})
        latest = store.get_latest_per_strategy()
        assert latest["one"]["pbo_basis"] == "single_trial"


class TestMcpAndDynamicWeights:
    def test_mcp_pbo_text(self):
        import investyo_mcp_server as srv

        assert srv._mcp_pbo_text({"pbo_basis": "single_trial", "pbo": 0.0}, 0.0) == "unmeasured (single trial)"
        assert srv._mcp_pbo_text({"pbo_basis": "cpcv", "pbo": 0.2}, 0.2) == 0.2
        assert srv._mcp_pbo_text({"pbo": 0.2}, "0.20") == "0.20"

    def test_dynamic_weights_gate_record_carries_basis(self):
        from signals.dynamic_weights import _gate_record

        rec = _gate_record("deployable", "x", False, {"pbo": 0.0, "n_trials": 1, "deployable": True}, "reports", None)
        assert rec["pbo"] == 0.0 and rec["pbo_basis"] == "single_trial"
        rec = _gate_record("unknown", None, False, None, None, "n/a")
        assert rec["pbo_basis"] is None


# ---------------------------------------------------------------------------
# Batch review 13 (br012): a null/NaN PBO is unmeasured and failed the gate
# closed -- it is never labelled single-trial / "passes by convention".
# ---------------------------------------------------------------------------
class TestUnmeasuredPboIsNeverSingleTrial:
    @pytest.mark.parametrize("pbo", [None, float("nan"), float("inf"), "x", True])
    def test_helpers_check_finiteness_first(self, pbo):
        assert pbo_basis(1, pbo) is None
        assert pbo_basis_of({"pbo": pbo, "n_trials": 1}) is None
        assert pbo_basis_of({"pbo": pbo, "pbo_basis": "single_trial"}) is None
        assert pbo_basis_of({"pbo": pbo, "dsr_inputs": {"n_trials": 1}}) is None
        assert format_pbo(pbo, "single_trial") == "unavailable"

    def test_finite_single_trial_unchanged(self):
        assert pbo_basis(1, 0.0) == "single_trial"
        assert pbo_basis_of({"pbo": 0.0, "pbo_basis": "single_trial"}) == "single_trial"

    def test_summary_of_nan_pbo_single_trial_run_has_no_basis(self):
        summary = _report(1, float("nan")).to_summary_dict()
        assert summary["pbo"] is None
        assert summary["pbo_basis"] is None
        assert summary["deployable"] is False  # failed closed, unchanged

    @pytest.mark.parametrize("render", ["_render_html_report", "_render_cpcv_report"])
    def test_html_reports_render_nan_pbo_as_na(self, tmp_path, render):
        harness = _harness(tmp_path)
        getattr(harness, render)(_report(1, float("nan")))
        html = "\n".join(p.read_text(encoding="utf-8") for p in Path(tmp_path).glob("*.html"))
        pbo_card = html.split("Probability of Overfitting (PBO)")[1][:1500]
        assert "(single trial)" not in pbo_card
        assert "by convention" not in pbo_card
        assert "N/A" in pbo_card

    def test_strategy_health_nan_pbo_has_no_basis(self, tmp_path):
        from pilots.strategy_health import pilot_strategy_health

        pilot = TestPilotsPayloads()._pilot()
        _write_summary(tmp_path, pilot.validation_strategy_id, n_trials=1, pbo=None,
                       pbo_basis="single_trial", deployable=False)
        payload = pilot_strategy_health(pilot, reports_dir=str(tmp_path))
        assert payload["pbo_basis"] is None

    def test_mcp_pbo_text_nan_is_not_single_trial(self):
        import investyo_mcp_server as srv

        assert srv._mcp_pbo_text({"pbo_basis": "single_trial", "pbo": None}, None) is None
        assert srv._mcp_pbo_text({"pbo_basis": "single_trial", "pbo": float("nan")}, "nan") == "nan"
