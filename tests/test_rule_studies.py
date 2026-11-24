"""Tests for execution/rule_studies.py (rule-study registry, S2)."""
from __future__ import annotations

from dataclasses import replace
from datetime import date
from types import SimpleNamespace

import pytest

from execution import rule_studies as rs
from settings import Settings


def test_s2_is_registered_as_pre_registered():
    s2 = rs.get_study("s2_atr_stop")
    assert s2 is not None
    assert s2.start_date == date(2026, 11, 24)
    assert dict(s2.arms) == {"A": 2.5, "B": 2.0, "C": 3.5}
    assert s2.control_arm == "A"
    assert s2.control_value == 2.5
    assert s2.control_setting == "PAPER_PIPELINE_ATR_STOP_MULTIPLE"
    assert (s2.planned_entries, s2.min_divergent, s2.hard_stop_weeks) == (100, 25, 26)
    assert s2.min_shadow_agreement == pytest.approx(0.90)
    assert s2.min_comparable_closes == 10
    assert s2.doc_path == "docs/experiments/s2_atr_stop.md"
    assert s2.treatment_arms == ("B", "C")


def test_active_studies_within_cap():
    assert len(rs.active_studies()) <= rs.MAX_ACTIVE_STUDIES == 2
    rs.validate_registry()


def test_registry_rejects_too_many_active_studies():
    base = rs.RULE_STUDIES[0]
    many = tuple(replace(base, study_id=f"s{i}_x") for i in range(rs.MAX_ACTIVE_STUDIES + 1))
    with pytest.raises(ValueError, match="MAX_ACTIVE_STUDIES"):
        rs.validate_registry(many)


def test_registry_rejects_bad_arms():
    base = rs.RULE_STUDIES[0]
    with pytest.raises(ValueError):
        rs.validate_registry((replace(base, arms={"A": 2.5, "B": 0.0}),))
    with pytest.raises(ValueError):
        rs.validate_registry((replace(base, control_arm="Z"),))
    with pytest.raises(ValueError):
        rs.validate_registry((base, base))


def test_arms_mapping_is_immutable():
    with pytest.raises(TypeError):
        rs.RULE_STUDIES[0].arms["B"] = 9.9  # type: ignore[index]


def test_paused_follows_live_control_setting():
    s2 = rs.get_study("s2_atr_stop")
    assert rs.pause_reason(s2, SimpleNamespace(PAPER_PIPELINE_ATR_STOP_MULTIPLE=2.5)) is None
    assert not rs.is_paused(s2, SimpleNamespace(PAPER_PIPELINE_ATR_STOP_MULTIPLE=2.5))
    assert rs.is_paused(s2, SimpleNamespace(PAPER_PIPELINE_ATR_STOP_MULTIPLE=3.0))
    assert rs.is_paused(s2, SimpleNamespace(PAPER_PIPELINE_ATR_STOP_MULTIPLE=0.0))
    assert rs.is_paused(s2, SimpleNamespace(PAPER_PIPELINE_ATR_STOP_MULTIPLE=float("nan")))
    assert rs.pause_reason(s2, SimpleNamespace()) == rs.PAUSE_CONTROL_UNAVAILABLE


def test_paused_reads_the_settings_singleton_by_default(monkeypatch):
    from settings import settings

    s2 = rs.get_study("s2_atr_stop")
    monkeypatch.setattr(settings, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", 2.5)
    assert not rs.is_paused(s2)
    monkeypatch.setattr(settings, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", 2.0)
    assert rs.is_paused(s2)


def test_registered_control_matches_the_shipped_default():
    assert Settings.model_fields["PAPER_PIPELINE_ATR_STOP_MULTIPLE"].default == rs.get_study("s2_atr_stop").control_value


def test_rule_study_settings_ship_on():
    # conftest's features-off baseline turns these off for other tests; the
    # shipped defaults stay ON (default-value policy).
    assert Settings.model_fields["RULE_STUDIES_ENABLED"].default is True
    assert Settings.model_fields["RULE_STUDY_MAX_UNIVERSE_SYMBOLS"].default == 25
