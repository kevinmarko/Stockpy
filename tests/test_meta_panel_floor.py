"""ml/meta_panel_floor.py: the thin-panel floor shared by the meta-labeler trainers
(br004 in scripts/train_meta_labelers.py, r19-05 in ml/forecast_backfill.py)."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from ml import meta_panel_floor as floor
from ml.meta_panel_floor import (
    CROSS_SECTIONAL_SIGNAL_IDS,
    MIN_CROSS_SECTIONAL_NAMES,
    MIN_PANEL_COVERAGE,
    panel_refusal_reason,
)

REPO = Path(__file__).resolve().parent.parent


def _names(n, prefix="S"):
    return [f"{prefix}{i:02d}" for i in range(n)]


def test_constants_are_the_operator_values():
    assert MIN_PANEL_COVERAGE == 0.80
    assert MIN_CROSS_SECTIONAL_NAMES == 8


def test_exactly_80_percent_is_allowed():
    req = _names(10)
    assert panel_refusal_reason("timeseries_momentum", req, req[:8], cross_sectional=False) is None
    assert panel_refusal_reason("timeseries_momentum", _names(5), _names(4), cross_sectional=False) is None


def test_just_under_80_percent_is_refused_with_counts_and_floor():
    req = _names(10)
    msg = panel_refusal_reason("timeseries_momentum", req, req[:7], cross_sectional=False)
    assert msg is not None
    assert "7/10" in msg and "80%" in msg
    assert panel_refusal_reason("timeseries_momentum", _names(5), _names(3), cross_sectional=False) is not None


def test_full_panel_passes():
    req = _names(25)
    assert panel_refusal_reason("x", req, req, cross_sectional=False) is None
    assert panel_refusal_reason("x", req, iter(req), cross_sectional=True) is None


def test_empty_request_fails_closed():
    msg = panel_refusal_reason("x", [], [], cross_sectional=False)
    assert msg is not None and "0/0" in msg
    assert panel_refusal_reason("x", [], ["A"], cross_sectional=True) is not None


def test_empty_survivors_refused():
    assert panel_refusal_reason("x", _names(10), [], cross_sectional=False) is not None


def test_duplicates_are_counted_once():
    # 10 requests listed twice are still 10; 8 survivors listed twice are still 8.
    req = _names(10) * 2
    surv = _names(8) * 2
    assert panel_refusal_reason("x", req, surv, cross_sectional=False) is None
    # 4 distinct survivors repeated many times do not reach 80% of 5 ... but do reach 4/5
    assert panel_refusal_reason("x", _names(5), ["S00"] * 9, cross_sectional=False) is not None


def test_survivor_that_was_never_requested_cannot_raise_coverage():
    req = _names(10)
    surv = req[:7] + ["EXTRA1", "EXTRA2", "EXTRA3"]
    msg = panel_refusal_reason("x", req, surv, cross_sectional=False)
    assert msg is not None and "7/10" in msg


def test_eight_name_rule_applies_only_when_cross_sectional():
    req = _names(7)
    assert panel_refusal_reason("timeseries_momentum", req, req, cross_sectional=False) is None
    msg = panel_refusal_reason("cross_sectional_momentum", req, req, cross_sectional=True)
    assert msg is not None
    assert "7/7" in msg and "cross-sectional" in msg and "8 names" in msg
    ok = _names(8)
    assert panel_refusal_reason("cross_sectional_momentum", ok, ok, cross_sectional=True) is None


def test_relative_floor_reported_before_the_absolute_one():
    msg = panel_refusal_reason("cross_sectional_momentum", _names(20), _names(5), cross_sectional=True)
    assert msg is not None and "80% of the requested universe" in msg


def test_pure_does_not_consume_or_mutate_inputs():
    req, surv = _names(10), _names(9)
    req_copy, surv_copy = list(req), list(surv)
    panel_refusal_reason("x", req, surv, cross_sectional=True)
    assert req == req_copy and surv == surv_copy


def test_message_text_matches_the_br004_wording_the_script_tests_rely_on():
    msg = panel_refusal_reason("x", _names(10), _names(5), cross_sectional=False)
    assert msg == (
        "only 5/10 requested symbols have usable price history "
        "(floor: 80% of the requested universe)"
    )


def test_script_aliases_are_the_shared_objects():
    import scripts.train_meta_labelers as trainer

    assert trainer.MIN_PANEL_COVERAGE == floor.MIN_PANEL_COVERAGE
    assert trainer.MIN_CROSS_SECTIONAL_NAMES == floor.MIN_CROSS_SECTIONAL_NAMES
    assert trainer._CROSS_SECTIONAL_SIGNAL_IDS is floor.CROSS_SECTIONAL_SIGNAL_IDS
    req = tuple(_names(10))
    panel = {s: object() for s in req[:5]}
    assert trainer._panel_refusal_reason("timeseries_momentum", req, panel) == panel_refusal_reason(
        "timeseries_momentum", req, req[:5], cross_sectional=False)


def test_cross_sectional_set_pins_the_registry_decision():
    """cross_sectional_momentum ranks across every surviving name (in the set);
    sector_quality_rank also overrides pre_compute but ranks within sector peer
    groups under its own MIN_SECTOR_SIZE rule, so it is deliberately outside the
    8-name floor (r19-05 decision); the per-ticker modules are outside too."""
    from signals.base import SignalModule
    from signals.registry import global_registry
    from ml.forecast_backfill_registry_bridge import BACKFILL_ELIGIBLE_SIGNAL_IDS

    def two_phase(name):
        return type(global_registry.get(name)).pre_compute is not SignalModule.pre_compute

    for name in CROSS_SECTIONAL_SIGNAL_IDS:
        assert two_phase(name), f"{name} must be a two-phase (pre_compute) module"
    structural = {n for n in BACKFILL_ELIGIBLE_SIGNAL_IDS if two_phase(n)}
    assert structural - CROSS_SECTIONAL_SIGNAL_IDS == {"sector_quality_rank"}
    assert CROSS_SECTIONAL_SIGNAL_IDS <= structural


@pytest.mark.repo_guard
def test_helper_is_pure_and_ml_does_not_import_scripts():
    tree = ast.parse((REPO / "ml" / "meta_panel_floor.py").read_text(encoding="utf-8"))
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module.split(".")[0])
    assert mods <= {"__future__", "typing"}
    for path in (REPO / "ml").glob("*.py"):
        src = path.read_text(encoding="utf-8")
        assert "from scripts" not in src and "import scripts" not in src, path.name
