"""``oos_paths_total`` / ``oos_paths_valid`` on ``ValidationReport`` and in the
harness's ``*_validation_summary.json``.

``validation.metrics.run_cpcv_evaluation`` reports how many CPCV paths it
evaluated and how many had a finite OOS Sharpe for the DSR-selected strategy
(its ``mean_oos_*`` aggregates skip the rest). ``ValidationReport`` carries the
two counts and writes them into ``to_summary_dict()`` (the summary JSON and the
validation-history rows). They are DISCLOSURE ONLY: ``deployable`` must read the
same with or without them, and a report built by a caller that does not pass
them records ``None`` (not recorded), never a made-up count.

Fully offline: ``ValidationReport`` is built directly (the ``_dummy_report``
pattern of ``tests/test_universe_coverage_gate.py``) and the harness runs on a
synthetic X/y with the universe/SPY lookups stubbed (as
``tests/test_harness_oos_gate.py`` does).
"""
from __future__ import annotations

import json
from math import comb

import numpy as np
import pandas as pd
import pytest

import validation.harness as harness_module
from execution.cost_model import TieredCostModel
from validation.harness import StrategyValidationHarness, ValidationReport


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.setattr(
        harness_module, "get_universe_with_survivorship_warning",
        lambda _d: (["SYN"], {"n_current": 1, "n_at_date": 1,
                              "n_delisted_in_period": 0, "estimated_bias_pct": 0.5}),
    )
    monkeypatch.setattr(harness_module, "_spy_return_series", lambda oos_index, s, e: None)


def _dummy_report(**overrides) -> ValidationReport:
    """A ValidationReport whose defaults pass every deployability gate (PBO 0.2,
    DSR 0.96, Sharpe 1.0, MaxDD 0.1), so a ``deployable=False`` below comes from
    an override, never from the baseline."""
    kwargs = dict(
        name="unit", start_date="2020-01-01", end_date="2024-12-31",
        sharpe=1.0, sortino=1.0, calmar=1.0, max_dd=0.1, turnover=0.05,
        hit_rate=0.55, avg_trade_pct=0.001, dsr=0.96, pbo=0.2, bias_report={},
        walk_forward_60_40=1.0, walk_forward_70_30=1.0, walk_forward_80_20=1.0,
        distribution=np.array([1.0, 1.1]), paths=[], n_trials=10,
    )
    kwargs.update(overrides)
    return ValidationReport(**kwargs)


class TestValidationReportCarriesTheCounts:
    def test_not_recorded_by_default_is_none_not_a_count(self):
        report = _dummy_report()
        assert report.oos_paths_total is None and report.oos_paths_valid is None
        summary = report.to_summary_dict()
        assert summary["oos_paths_total"] is None
        assert summary["oos_paths_valid"] is None

    def test_passed_counts_are_stored_and_written_as_ints(self):
        report = _dummy_report(oos_paths_total=45, oos_paths_valid=17)
        assert (report.oos_paths_total, report.oos_paths_valid) == (45, 17)
        summary = report.to_summary_dict()
        assert summary["oos_paths_total"] == 45 and summary["oos_paths_valid"] == 17
        assert type(summary["oos_paths_total"]) is int and type(summary["oos_paths_valid"]) is int

    def test_summary_round_trips_through_json_with_and_without_counts(self):
        for report, expected in (
            (_dummy_report(oos_paths_total=45, oos_paths_valid=17), (45, 17)),
            (_dummy_report(), (None, None)),
        ):
            back = json.loads(json.dumps(report.to_summary_dict()))
            assert (back["oos_paths_total"], back["oos_paths_valid"]) == expected

    def test_zero_valid_paths_is_recorded_as_zero_not_dropped(self):
        summary = _dummy_report(oos_paths_total=45, oos_paths_valid=0).to_summary_dict()
        assert summary["oos_paths_total"] == 45 and summary["oos_paths_valid"] == 0

    @pytest.mark.parametrize("counts", [
        {},
        {"oos_paths_total": 45, "oos_paths_valid": 45},
        {"oos_paths_total": 45, "oos_paths_valid": 17},
        {"oos_paths_total": 45, "oos_paths_valid": 0},
        {"oos_paths_total": 0, "oos_paths_valid": 0},
    ])
    def test_deployable_is_identical_with_or_without_the_counts_when_passing(self, counts):
        baseline = _dummy_report()
        report = _dummy_report(**counts)
        assert baseline.deployable is True
        assert report.deployable is True
        assert report.to_summary_dict()["deployable"] is True

    @pytest.mark.parametrize("failing", [
        {"dsr": 0.5},
        {"pbo": 0.7},
        {"sharpe": 0.1},
        {"max_dd": 0.4},
        {"dsr": float("nan")},
    ])
    def test_deployable_stays_false_whatever_the_counts_say(self, failing):
        """A fully-valid count does not rescue a failing report, and a sparse
        count does not change why it fails."""
        without = _dummy_report(**failing)
        assert without.deployable is False
        for counts in ({"oos_paths_total": 45, "oos_paths_valid": 45},
                       {"oos_paths_total": 45, "oos_paths_valid": 17}):
            assert _dummy_report(**failing, **counts).deployable is False

    def test_every_other_summary_field_is_unchanged_by_the_counts(self):
        base = _dummy_report().to_summary_dict()
        with_counts = _dummy_report(oos_paths_total=45, oos_paths_valid=17).to_summary_dict()
        assert set(with_counts) == set(base)  # the keys are present either way
        differing = {k for k in base if k != "report_date" and base[k] != with_counts[k]}
        assert differing == {"oos_paths_total", "oos_paths_valid"}


# ---------------------------------------------------------------------------
# End to end: harness.run() -> run_cpcv_evaluation -> report -> summary JSON
# ---------------------------------------------------------------------------

def _synthetic_xy(n=300, seed=13):
    idx = pd.date_range("2015-01-01", periods=n, freq="B")
    rng = np.random.default_rng(seed)
    X = pd.DataFrame({"feat": np.arange(n, dtype=float)}, index=idx)
    y = pd.Series(rng.normal(0.0003, 0.007, size=n), index=idx)
    return X, y


def _flat_then_active_strategy_fn(idx, flat_rows):
    """Exactly 0.0 (no position) for the first ``flat_rows`` bars, then a small
    positive drift with a +/-wobble (so the active part has a defined Sharpe).
    turnover=0.0 keeps the flat days exactly zero after the harness's cost
    adjustment, as in tests/test_harness_oos_gate.py's half-zero fixture. The
    series is built once so every call sees identical numbers."""
    sign = np.resize([1.0, -1.0], len(idx))
    rets = pd.Series(np.where(np.arange(len(idx)) < flat_rows, 0.0, 0.001 + sign * 0.0005), index=idx)

    def strategy_fn(X_train, y_train, X_test, y_test):
        return [{
            "params": "flat_then_active",
            "train_returns": rets.reindex(y_train.index).dropna(),
            "test_returns": rets.reindex(y_test.index).dropna(),
            "turnover": 0.0,
        }]
    return strategy_fn


def _run_harness(tmp_path, X, y, strategy_fn, name="sparse_s"):
    harness = StrategyValidationHarness(
        strategy_fn=strategy_fn, universe_fn=lambda _d: ["SYN"], cost_model=TieredCostModel(),
        n_cpcv_splits=5, n_test_splits=2, reports_dir=str(tmp_path), record_to_history_db=False,
    )
    report = harness.run(start_date="2015-01-01", end_date="2016-03-01", X=X, y=y, strategy_name=name)
    summary = json.loads((tmp_path / f"{name}_validation_summary.json").read_text(encoding="utf-8"))
    return report, summary


class TestHarnessRecordsTheCounts:
    N_SPLITS, N_TEST_SPLITS = 5, 2

    def test_sparse_strategy_counts_reach_the_report_and_the_summary_json(self, tmp_path):
        X, y = _synthetic_xy()
        # 300 rows -> five 60-row blocks; the first 180 rows (blocks 0-2) are flat, so the
        # C(3, 2) = 3 paths whose test blocks are both flat have no measurable OOS Sharpe.
        report, summary = _run_harness(tmp_path, X, y, _flat_then_active_strategy_fn(X.index, 180))

        n_paths = comb(self.N_SPLITS, self.N_TEST_SPLITS)
        n_valid = n_paths - comb(3, self.N_TEST_SPLITS)
        assert (report.oos_paths_total, report.oos_paths_valid) == (n_paths, n_valid) == (10, 7)
        assert (summary["oos_paths_total"], summary["oos_paths_valid"]) == (10, 7)

    def test_fully_active_strategy_has_valid_equal_to_total(self, tmp_path):
        X, y = _synthetic_xy()
        report, summary = _run_harness(tmp_path, X, y, _flat_then_active_strategy_fn(X.index, 0))
        assert (report.oos_paths_total, report.oos_paths_valid) == (10, 10)
        assert (summary["oos_paths_total"], summary["oos_paths_valid"]) == (10, 10)

    def test_counts_never_move_the_verdict(self, tmp_path, monkeypatch):
        """Run the same strategy twice: once as shipped, once with the two keys
        stripped from the CPCV result (an older ``run_cpcv_evaluation``). Every
        verdict number and ``deployable`` match; only the counts differ, and the
        stripped run records None (not recorded)."""
        X, y = _synthetic_xy()
        real_cpcv = harness_module.run_cpcv_evaluation

        def _without_counts(*args, **kwargs):
            result = real_cpcv(*args, **kwargs)
            return {k: v for k, v in result.items() if k not in ("oos_paths_total", "oos_paths_valid")}

        with_dir, without_dir = tmp_path / "with", tmp_path / "without"
        report, summary = _run_harness(with_dir, X, y, _flat_then_active_strategy_fn(X.index, 180))
        monkeypatch.setattr(harness_module, "run_cpcv_evaluation", _without_counts)
        stripped_report, stripped_summary = _run_harness(
            without_dir, X, y, _flat_then_active_strategy_fn(X.index, 180))

        assert (stripped_report.oos_paths_total, stripped_report.oos_paths_valid) == (None, None)
        assert (stripped_summary["oos_paths_total"], stripped_summary["oos_paths_valid"]) == (None, None)
        assert report.deployable is stripped_report.deployable
        for field in ("dsr", "pbo", "sharpe", "max_dd", "mean_oos_sharpe"):
            assert getattr(report, field) == pytest.approx(
                getattr(stripped_report, field), abs=1e-9, nan_ok=True), field
        for key in ("deployable", "dsr", "pbo", "sharpe", "max_drawdown"):
            assert summary[key] == stripped_summary[key], key
