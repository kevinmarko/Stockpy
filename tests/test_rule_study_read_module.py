"""The rule-study / entry-decision report cores moved out of the CLIs.

``execution/rule_study_read.py`` and ``execution/entry_decision_read.py`` hold
the report code; ``scripts/rule_study_report.py`` and
``scripts/entry_decision_report.py`` are thin CLIs that re-export every moved
name. Pinned here: the re-exports, that the read modules never bootstrap, and
``build_report(compute_results=False)``.
"""
from __future__ import annotations

import ast
import json
import pathlib

import pytest

from execution import entry_decision_read as edr
from execution import rule_study_read as rsr
from scripts import entry_decision_report as edr_cli
from scripts import rule_study_report as rsr_cli
from tests.test_rule_study_report import SMALL, TODAY, _cohort, _real

_REPO = pathlib.Path(__file__).resolve().parent.parent

RULE_STUDY_MOVED = (
    "_DEGENERATE_STD", "_ET", "_MATCH_TOLERANCE_S", "ROW_LOST_WARN_SHARE", "TAIL_PCT",
    "VERDICT_ADOPT", "VERDICT_KEEP", "VERDICT_SHADOW_INVALID", "VERDICT_UNDERPOWERED",
    "_et_date", "_finite", "_leg_counts", "_leg_net", "_load_real_closes", "_pct", "_same_exit",
    "_today_et", "_ts", "arm_pairs", "close_family", "divergent_count", "guard_blocked_counts", "entry_table",
    "freeze_or_load_read", "frozen_read_path", "read_pending_reason", "shadow_agreement",
    "sign_flip_lower_bound", "weeks_elapsed",
    # S3 entry-study read (2026-11-24)
    "session_days", "_week_key", "holm_adjust", "holm_thresholds", "_sign_patterns", "exact_sign_flip_p", "entry_sign_flip_test", "profile_difference", "_leg_day", "_weight", "entry_day_legs", "_day_set", "_parse_observed", "entry_agreement", "_divergence", "_build_entry_report", "_load_entry_decisions", "_load_observed_sessions", "_load_benchmark_closes", "DRAWDOWN_MULTIPLE", "_WEIGHT_KEY_DECIMALS", "EXACT_SIGN_FLIP_MAX_CLUSTERS", "_ZERO_CLUSTER_TOL", "VERDICT_NOT_MEASURED", "LOWER_BOUND_NOTE",
    # S3 wave 2 (2026-11-24): calendar-time beta-adjusted book
    "_holm_order", "StoredCloses", "estimate_beta", "_leg_book", "_book_records", "_paired_book",
    "_own_book", "_sizing_only_floor", "recommend_arm", "_bars_lookback", "_load_leg_closes",
    "_entry_decision_db_absent", "BETA_LOOKBACK_SESSIONS", "BETA_MIN_SESSIONS", "BETA_VASICEK_MIN_LEGS", "vasicek_betas",
    "CLOSE_PENDING_GRACE_SESSIONS", "_BARS_PRE_START_DAYS",
    # S3 amendment 8 (2026-11-25): legs before a re-based start are left out
    "legs_from_start", "freeze_identity", "_frozen_is_stale", "_sleeve_frozen_is_stale", "_parse_instant",
    "_snapshot_sleeve_cash", "_sleeve_snapshot_fields",
    # Stage 2 (2026-11-24): the market-adjusted paper-sleeve read (separate freeze)
    "_build_entry_core", "_sign", "SLEEVE_BLOCK_NOTE", "SLEEVE_CONTRADICT_SE", "SLEEVE_NOT_RUN_SIZING_ONLY",
    "SLEEVE_STATUS_PROGRESS", "SLEEVE_STATUS_PENDING", "SLEEVE_STATUS_FROZEN", "SLEEVE_ENTRY_FEES_KEY",
    "_sleeve_open_cost", "_fixed_read_days", "sleeve_run_arms", "_week_cluster_se", "sleeve_legs_from_rows",
    "_capacity_by_arm", "_shadow_is_frozen", "build_sleeve_read", "sleeve_read_path", "capacity_skips_path",
    "_hide_sleeve_verdicts", "freeze_or_load_sleeve_read", "_iso_utc", "_load_closed_trades", "_NOT_GIVEN",
    "_open_entry_fees", "sleeve_strategy_ids", "_load_sleeve_legs", "_load_capacity_skips",
    "SLEEVE_MAX_CAPACITY_SKIP_SHARE", "SLEEVE_MAX_COVERAGE_GAP_SHARE", "SLEEVE_MAX_LOST_EVIDENCE_SHARE",
    "SLEEVE_MIN_LOST_LEGS", "_sleeve_hold_spy", "_pair_parts", "_sleeve_pair", "_sleeve_notional", "_sleeve_raw_pnl",
    "SLEEVE_MIN_DIVERGENT_WEEKS",
    "_int_count", "_shadow_beta_prior", "_publish_once", "_sleeve_market_caps", "_snapshot_market_cap",
    # D2 PR 2 (2026-11-28): the S4 deferral read
    "DEFERRAL_B_ZERO_STATUSES",
    "DEFERRAL_DROPPED_STATUSES",
    "DEFERRAL_IDENTITY_KEYS",
    "DEFERRAL_KNOWN_STATUSES",
    "DEFERRAL_PROGRESS_KEYS",
    "DEFERRAL_STATUS_OPENED",
    "DEFERRAL_STATUS_PENDING",
    "_DEFERRAL_DROP_KEYS",
    "_PRIOR_CLOSE_REL_TOL",
    "_build_deferral_report",
    "_deferral_exploratory",
    "_deferral_mark",
    "_deferral_pending_reason",
    "_is_deferral",
    "_leg_entry_instant",
    "_load_deferrals",
    "_mean",
    "_session_close_utc",
    "_split",
    "deferral_entries",
    # D2 S6 PR 2 (2026-11-28): the S6 sizing read
    "_mark_leg",
    "VERDICT_NOT_COMPARABLE",
    "SIZING_DIVERGENT_TOL",
    "SIZING_PROGRESS_KEYS",
    "SIZING_IDENTITY_KEYS",
    "_SIZING_RETURN_TOL",
    "_SIZING_DROP_KEYS",
    "_is_sizing",
    "sizing_entries",
    "_sizing_weight_totals",
    "_sizing_exploratory",
    "_build_sizing_report",
    "_load_sizing",
    "_sizing_pending_reason",
    # Batch review 11 (2026-11-29): the S4/S6 hard-stop cohort cutoff
    "_cut_at_hard_stop",
    "_hard_stop_disclosure",
    "_coverage_through",
    # S2/S3 hard-stop cut (operator, 2026-11-29)
    "_cut_sessions_at_hard_stop",
    "_entry_hard_stop_disclosure",
    # D2 S5 PR 2 (2026-11-29): the S5 exit-rules read
    "EXIT_RULES_PROGRESS_KEYS",
    "EXIT_RULES_IDENTITY_KEYS",
    "_MARK_REL_TOL",
    "_EXIT_SESSIONS",
    "_is_exit_rules",
    "activation_multiple",
    "_exit_profile_dicts",
    "_exit_rules_exploratory",
    "_build_exit_rules_report",
    "_exit_rules_pending_reason",
    "_null_top_exploratory",
)
ENTRY_DECISION_MOVED = (
    "_ET", "COUNT_HORIZON", "LABEL", "NON_VERDICTS", "RULE_COLUMNS", "STUDIES", "_group_counts",
    "_groups", "_kelly_strata", "_load_sessions", "_past_window", "_public_cmp", "_study_status",
    "_today_et", "build_report",
)


@pytest.mark.parametrize("name", RULE_STUDY_MOVED)
def test_rule_study_script_re_exports_the_moved_name(name):
    assert getattr(rsr_cli, name) is getattr(rsr, name)


@pytest.mark.parametrize("name", ENTRY_DECISION_MOVED)
def test_entry_decision_script_re_exports_the_moved_name(name):
    assert getattr(edr_cli, name) is getattr(edr, name)


def test_every_public_rule_study_read_name_is_re_exported():
    tree = ast.parse((_REPO / "execution" / "rule_study_read.py").read_text())
    defined = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
    defined |= {t.id for n in tree.body if isinstance(n, ast.Assign) for t in n.targets
                if isinstance(t, ast.Name)}
    defined.discard("logger")  # module logger, not a moved report name
    assert defined - set(RULE_STUDY_MOVED) == {"build_report"}  # wrapped, see below
    assert callable(rsr_cli.build_report)


@pytest.mark.parametrize("path", ["execution/rule_study_read.py", "execution/entry_decision_read.py"])
def test_read_modules_never_bootstrap_or_import_scripts(path):
    tree = ast.parse((_REPO / path).read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("scripts"), node.module
        if isinstance(node, ast.Import):
            assert not any(a.name.startswith("scripts") for a in node.names)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id != "bootstrap"


def test_script_build_report_matches_the_read_module():
    legs = _cohort(SMALL, 24)
    a = rsr_cli.build_report(SMALL, legs, _real(legs), TODAY)
    b = rsr.build_report(SMALL, legs, _real(legs), TODAY)
    assert json.dumps(a, default=str, sort_keys=True) == json.dumps(b, default=str, sort_keys=True)
    assert a["results"]["B"]["verdict"] == rsr.VERDICT_ADOPT


def test_compute_results_false_past_the_read_point_returns_no_results(monkeypatch):
    def no_bootstrap(*a, **k):
        raise AssertionError("bootstrap must not run when compute_results=False")

    monkeypatch.setattr(rsr, "sign_flip_lower_bound", no_bootstrap)
    monkeypatch.setattr(rsr, "arm_pairs", no_bootstrap)
    legs = _cohort(SMALL, 24)
    rep = rsr.build_report(SMALL, legs, _real(legs), TODAY, compute_results=False)
    assert rep["read_point"] is True and rep["read_point_reason"]
    assert rep["results"] is None and rep["recommended_arm"] is None
    assert rep["shadow_agreement"]["rate"] == pytest.approx(1.0)
    blob = json.dumps(rep, default=str)
    assert "mean_d" not in blob and "lower_bound" not in blob and "verdict" not in blob


def test_compute_results_false_through_the_cli_wrapper_too():
    legs = _cohort(SMALL, 24)
    rep = rsr_cli.build_report(SMALL, legs, _real(legs), TODAY, compute_results=False)
    assert rep["read_point"] is True and rep["results"] is None


def test_close_series_copy_matches_the_fill_script():
    import pandas as pd

    from scripts import fill_entry_decision_outcomes as fill

    bars = pd.DataFrame({"Close": [1.0, "x", 3.0]})
    pd.testing.assert_series_equal(edr.close_series(bars), fill.close_series(bars))
    for bad in (None, pd.DataFrame(), pd.DataFrame({"Open": [1.0]})):
        assert edr.close_series(bad) is None and fill.close_series(bad) is None
