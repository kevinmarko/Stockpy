"""Feature Flags editor field kinds (GET/PUT /settings/feature-flags).

Regression: the PAPER_PIPELINE_* numeric DANGEROUS_KEYS (#1224/#1236) fell
through to kind "bool", so the screen drew ATR multiple 2.5 as an on/off
switch and every numeric write was rejected ``expected_boolean``. These tests
pin that every served field's kind matches its Settings annotation, and that a
numeric write validates as a number with the Field's bounds.
"""

from __future__ import annotations

import typing

import pytest

import api.pilots_api as pilots_api
from settings import Settings

PAPER_NUMERIC_KEYS = {
    "PAPER_PIPELINE_PROBE_WEIGHT": "float",
    "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY": "int",
    "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR": "int",
    "PAPER_PIPELINE_ATR_STOP_MULTIPLE": "float",
    "PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS": "int",
    "PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS": "int",
    "PAPER_PIPELINE_MAX_RUNUP_20D": "float",
    "PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER": "float",
}


def _served_specs():
    return {
        key: (kind, extras)
        for _group, specs in pilots_api._FEATURE_FLAGS_GROUPS
        for key, kind, extras in specs
    }


def _field_bounds(key):
    lo = hi = None
    for meta in Settings.model_fields[key].metadata:
        if getattr(meta, "ge", None) is not None:
            lo = meta.ge
        if getattr(meta, "le", None) is not None:
            hi = meta.le
    return lo, hi


@pytest.mark.parametrize("key,kind", sorted(PAPER_NUMERIC_KEYS.items()))
def test_paper_pipeline_numeric_keys_are_numbers_with_field_bounds(key, kind):
    served_kind, extras = _served_specs()[key]
    assert served_kind == kind
    lo, hi = _field_bounds(key)
    assert extras["min"] == lo
    assert extras["max"] == hi


def test_no_non_bool_setting_is_served_as_a_switch():
    for key, (kind, _extras) in _served_specs().items():
        field = Settings.model_fields.get(key)
        if field is None or kind != "bool":
            continue
        assert field.annotation is bool, f"{key} is {field.annotation} but served as bool"


def test_derivation_covers_a_numeric_key_missing_from_the_explicit_map(monkeypatch):
    monkeypatch.delitem(
        pilots_api._FEATURE_FLAGS_NON_BOOL_SPECS, "PAPER_PIPELINE_MAX_RUNUP_20D"
    )
    kind, extras = pilots_api._feature_flag_spec("PAPER_PIPELINE_MAX_RUNUP_20D")
    assert kind == "float"
    assert (extras["min"], extras["max"]) == (0.0, 2.0)


def test_literal_annotation_derives_an_enum():
    kind, extras = pilots_api._feature_flag_spec("BROKER_BACKEND")
    annotation = Settings.model_fields["BROKER_BACKEND"].annotation
    assert typing.get_origin(annotation) is typing.Literal
    assert kind == "enum"
    assert extras["options"] == ["fmp_paper"]


def test_payload_renders_numbers_not_booleans():
    payload = pilots_api._settings_editor_payload(
        pilots_api._FEATURE_FLAGS_GROUPS, pilots_api._FEATURE_FLAGS_INDEX
    )
    fields = {f["key"]: f for g in payload["groups"] for f in g["fields"]}
    for key in PAPER_NUMERIC_KEYS:
        assert fields[key]["type"] == "number", key
        assert fields[key]["min"] is not None
        assert fields[key]["max"] is not None


def _validate(values, confirm, monkeypatch):
    """Run the PUT validator without touching .env or the runtime store."""
    writes = {}

    def _fake_write(*args, **kwargs):
        writes["args"] = args
        writes["kwargs"] = kwargs
        return None

    monkeypatch.setattr(pilots_api.env_io, "write_many_atomic", _fake_write)
    monkeypatch.setattr(
        pilots_api, "_apply_live_overrides", lambda to_write, actor=None: {}
    )
    return pilots_api._validate_and_write_payload(
        values, pilots_api._FEATURE_FLAGS_INDEX, confirm=confirm
    ), writes


def test_numeric_write_is_not_rejected_as_expected_boolean(monkeypatch):
    key = "PAPER_PIPELINE_ATR_STOP_MULTIPLE"
    result, writes = _validate({key: 2.5}, {key: key}, monkeypatch)
    assert result["rejected"] == {}
    assert result["written"] == {key: 2.5}
    assert writes["args"][0] == {key: 2.5}


def test_numeric_write_out_of_range_is_rejected(monkeypatch):
    key = "PAPER_PIPELINE_MAX_RUNUP_20D"
    result, writes = _validate({key: 5.0}, {key: key}, monkeypatch)
    assert result["rejected"][key] == "out_of_range"
    assert writes == {}


def test_boolean_write_to_a_numeric_key_is_rejected(monkeypatch):
    key = "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY"
    result, writes = _validate({key: True}, {key: key}, monkeypatch)
    assert result["rejected"][key] == "expected_number"
    assert writes == {}


def test_hmm_calibration_parameters_are_served_in_regime_model():
    groups = dict(pilots_api._TUNABLE_GROUPS)
    keys = {spec[0]: spec for spec in groups["Regime Model"]}
    assert keys["HMM_CALIBRATION_TEMPERATURE"][1] == "float"
    assert keys["HMM_CALIBRATION_TEMPERATURE"][2]["min"] == 1.0
    assert keys["HMM_CALIBRATION_SMOOTHING_SESSIONS"][1] == "int"
    assert (keys["HMM_CALIBRATION_SMOOTHING_SESSIONS"][2]["min"],
            keys["HMM_CALIBRATION_SMOOTHING_SESSIONS"][2]["max"]) == (1, 20)
    assert keys["HMM_SIDEWAYS_RISK_WEIGHT"][1] == "float"
    assert (keys["HMM_SIDEWAYS_RISK_WEIGHT"][2]["min"],
            keys["HMM_SIDEWAYS_RISK_WEIGHT"][2]["max"]) == (0.0, 1.0)


def test_trade_quality_panel_turn_on_values_are_the_shipped_defaults():
    """The Paper Broker panel's "Turn on" restores each control's shipped
    default (#1249). Parse its TRADE_QUALITY_CONTROLS table and compare with
    the Settings field defaults so the two can't drift apart."""
    import re
    from pathlib import Path

    src = (
        Path(__file__).resolve().parents[1]
        / "webapp/src/components/TradeQualityControlsPanel.tsx"
    ).read_text()
    pairs = re.findall(r'key: "([A-Z0-9_]+)",.*?proposed: ([^,\n]+),', src, re.S)
    assert len(pairs) == 7
    # The three entry caps ship OFF since 2026-11-25 (operator: no caps; S3
    # amendment 8). Their "Turn on" value is the one S3's arm measures for that
    # cap (G daily 3, B sector 2, C run-up 0.10), so the two cannot drift apart.
    from execution.rule_studies import get_study

    prof = get_study("s3_entry_rules").entry_profiles
    s3_cap = {
        "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY": prof["G"].max_new_entries_per_day,
        "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR": prof["B"].max_positions_per_sector,
        "PAPER_PIPELINE_MAX_RUNUP_20D": prof["C"].max_runup_20d,
    }
    for key, raw in pairs:
        if raw == "null":
            continue  # the cooldown has no button of its own
        proposed = {"true": True, "false": False}.get(raw)
        if proposed is None:
            proposed = float(raw)
        if key in s3_cap:
            assert Settings.model_fields[key].default == 0, key
            assert s3_cap[key] == proposed, key
            continue
        if key == "PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS":
            # Off by default since 2026-11-25 (operator: no entry caps; S3
            # amendment 8); the button proposes the old 5 days.
            assert Settings.model_fields[key].default == 0, key
            assert proposed == 5, key
            continue
        assert Settings.model_fields[key].default == proposed, key


# ---------------------------------------------------------------------------
# Opus API audit f0716 (2026-11-30): a /settings/* .env write also rewrites a
# stored runtime-flags override of the same key (CLAUDE.md: precedence is
# shell env > store > .env, so a stale stored value silently wins). Before,
# only a key live-applied "immediately" touched the store.
# ---------------------------------------------------------------------------
_SYNC_KEY = "PAPER_PIPELINE_ATR_STOP_MULTIPLE"


def _write_not_live(values, monkeypatch):
    """The PUT path with .env mocked and the live apply reporting the key as
    NOT applied immediately (not live-safe, env-pinned, or refused)."""
    monkeypatch.setattr(pilots_api.env_io, "write_many_atomic", lambda *a, **k: None)
    monkeypatch.setattr(
        pilots_api, "_apply_live_overrides",
        lambda to_write, actor=None: {k: "next_daemon_restart" for k in to_write},
    )
    return pilots_api._validate_and_write_payload(
        values, pilots_api._FEATURE_FLAGS_INDEX, confirm={k: k for k in values}
    )


def test_env_write_rewrites_an_existing_store_override(monkeypatch):
    import runtime_flags
    import runtime_flags_writer

    planted = runtime_flags_writer.write_override(_SYNC_KEY, 2.0, actor="test")
    assert planted.ok, planted.reason
    result = _write_not_live({_SYNC_KEY: 3.0}, monkeypatch)
    flags, error = runtime_flags.load_store()
    assert error is None
    assert flags[_SYNC_KEY] == 3.0
    assert result["store_conflict"] is None


def test_env_write_without_a_store_override_leaves_the_store_alone(monkeypatch):
    import runtime_flags

    result = _write_not_live({_SYNC_KEY: 3.0}, monkeypatch)
    flags, _error = runtime_flags.load_store()
    assert _SYNC_KEY not in flags
    assert result["store_conflict"] is None


def test_store_override_that_cannot_be_rewritten_is_reported(monkeypatch):
    import runtime_flags_writer

    monkeypatch.setattr(
        runtime_flags_writer, "sync_override_after_env_write",
        lambda key, value, actor="", path=None: runtime_flags_writer.WriteResult(
            key=key, ok=False, reason="refused for the test"),
    )
    result = _write_not_live({_SYNC_KEY: 3.0}, monkeypatch)
    conflict = result["store_conflict"]
    assert conflict["keys"] == [_SYNC_KEY]
    assert conflict["reasons"][_SYNC_KEY] == "refused for the test"
    assert "store" in result["note"].lower()


def test_fmp_boost_until_is_served_as_an_iso_string(monkeypatch):
    """FMP_PLAN_BOOST_UNTIL (Optional[datetime], DANGEROUS_KEYS) is a text field,
    never a switch, and its value travels as ISO text (None = no boost)."""
    from datetime import datetime

    from settings import settings

    assert _served_specs()["FMP_PLAN_BOOST_UNTIL"][0] == "str"
    monkeypatch.setattr(settings, "FMP_PLAN_BOOST_UNTIL", datetime.fromisoformat("2027-01-01T00:00:00-05:00"))
    payload = pilots_api._settings_editor_payload(
        pilots_api._FEATURE_FLAGS_GROUPS, pilots_api._FEATURE_FLAGS_INDEX
    )
    fields = {f["key"]: f for g in payload["groups"] for f in g["fields"]}
    assert fields["FMP_PLAN_BOOST_UNTIL"]["value"] == "2027-01-01T00:00:00-05:00"
    assert fields["FMP_PLAN_BOOST_UNTIL"]["type"] == "string"
    assert fields["FMP_PLAN_30D_LIMIT_MB"]["type"] == "number"


def test_fmp_boost_until_validates_iso_text_and_blank():
    """The runtime-flags write path validates through validate_assignment: an ISO
    string parses (naive allowed; fmp_usage reads naive as US/Eastern) and a
    blank value means no boost."""
    from settings import settings

    s = settings.model_copy()
    Settings.__pydantic_validator__.validate_assignment(s, "FMP_PLAN_BOOST_UNTIL", "2027-01-01T00:00-05:00")
    assert s.FMP_PLAN_BOOST_UNTIL.isoformat() == "2027-01-01T00:00:00-05:00"
    Settings.__pydantic_validator__.validate_assignment(s, "FMP_PLAN_BOOST_UNTIL", "")
    assert s.FMP_PLAN_BOOST_UNTIL is None
