"""Audit group D (w217): rule-study adoption keys must be matched or disclosed
by ``execution/validation_owner``; S5's exit keys also block deployability."""
import pytest

import execution.validation_owner as vo
from execution.rule_study_promotion import ALLOWED_KEYS
from tests.test_validation_owner import TODAY, _settings, _write  # noqa: F401

#: Keys ``live_paper_rules_config`` compares against the pre-registered variants.
_MATCHED = {
    "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY",
    "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR",
    "PAPER_PIPELINE_MAX_RUNUP_20D",
    "PAPER_PIPELINE_ATR_STOP_MULTIPLE",
}
#: Key -> a value that turns it "on", for the disclosure check.
_ON = {
    "PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER": 0.5,
    "PAPER_PIPELINE_REGIME_VETO_ENABLED": True,
    "PAPER_PIPELINE_FLAT_PROBE_SIZING": True,
    "PAPER_PIPELINE_TRAILING_STOP_ENABLED": True,
    "PAPER_PIPELINE_TIME_STOP_SESSIONS": 5,
}


def test_every_adoptable_key_is_matched_or_disclosed():
    """The guard: a new adoptable key must be wired into the owner (matched in
    ``live_paper_rules_config`` or disclosed in ``unreplayed_settings``)."""
    assert set(ALLOWED_KEYS) - _MATCHED == set(_ON), (
        "a new ALLOWED_KEYS entry: add it to live_paper_rules_config (+ _MATCHED) or "
        "unreplayed_settings (+ _ON) in this test")
    base = vo.live_paper_rules_config(_settings())
    for key in _MATCHED:
        changed = vo.live_paper_rules_config(_settings(**{key: 3}))
        assert changed != base, f"{key} is listed as matched but live_paper_rules_config ignores it"
    for key, on in _ON.items():
        got = vo.unreplayed_settings(_settings(**{key: on}))
        assert any(key in d for d in got), f"{key} active but not disclosed"


@pytest.mark.parametrize("key,on", [
    ("PAPER_PIPELINE_TRAILING_STOP_ENABLED", True),
    ("PAPER_PIPELINE_TIME_STOP_SESSIONS", 5),
])
def test_active_s5_exit_rule_blocks_an_otherwise_deployable_verdict(tmp_path, key, on):
    _write(tmp_path)
    assert vo.resolve_validation("main_pipeline", settings_obj=_settings(),
                                 reports_dir=tmp_path, today=TODAY).deployable is True
    v = vo.resolve_validation("main_pipeline", settings_obj=_settings(**{key: on}),
                              reports_dir=tmp_path, today=TODAY)
    assert v.deployable is False
    assert key in v.reason and any(key in d for d in v.disclosures)


def test_inactive_s5_keys_change_nothing(tmp_path):
    _write(tmp_path)
    v = vo.resolve_validation(
        "main_pipeline",
        settings_obj=_settings(PAPER_PIPELINE_TRAILING_STOP_ENABLED=False, PAPER_PIPELINE_TIME_STOP_SESSIONS=0),
        reports_dir=tmp_path, today=TODAY)
    assert v.deployable is True and v.disclosures == ()
