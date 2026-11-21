"""execution/validation_owner.py: which validation covers an order, and does it pass.

Fixtures mirror the real file shape written by
scripts/refresh_validations.py (harness summary + ``paper_rules_diagnostics``).
"""

from __future__ import annotations

import json
import os
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from execution import validation_owner as vo
from validation import thresholds as thr
from validation.paper_rules_replay import VARIANTS

TODAY = date(2026, 11, 21)


def _settings(**over):
    base = dict(
        HMM_REGIME_CALIBRATION_ENABLED=False,
        PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY=0,
        PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR=0,
        PAPER_PIPELINE_ATR_STOP_MULTIPLE=0.0,
        PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS=5,  # the live default, inert while the stop is off
        PAPER_PIPELINE_MAX_RUNUP_20D=0.0,
        PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS=0,
        PAPER_PIPELINE_PROBE_WEIGHT=0.0,
        HMM_CALIBRATION_TEMPERATURE=1.0,
        HMM_CALIBRATION_SMOOTHING_SESSIONS=1,
        HMM_SIDEWAYS_RISK_WEIGHT=0.5,
    )
    base.update(over)
    return SimpleNamespace(**base)


def _settings_for(spec):
    return _settings(
        HMM_REGIME_CALIBRATION_ENABLED=spec.regime == "calibrated",
        PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY=spec.entry_cap,
        PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR=spec.sector_cap,
        PAPER_PIPELINE_ATR_STOP_MULTIPLE=spec.atr_stop_multiple,
        PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS=spec.cooldown_days if spec.atr_stop_multiple else 5,
        PAPER_PIPELINE_MAX_RUNUP_20D=spec.max_runup_20d,
    )


def _variant_diag(key, *, sharpe=0.9, max_dd=0.12):
    spec = VARIANTS[key]
    return {
        "strategy_id": spec.strategy_id,
        "deployable_authoritative": False,
        "calibration_cell": {"T": 1.0, "k": 1, "w": 0.5} if spec.regime == "calibrated" else None,
        "headline": {"full": {"n_days": 1500, "span": "x", "sharpe": sharpe,
                              "max_drawdown": max_dd, "total_return": 0.4},
                     "from_2025": {}},
    }


def _write(tmp_path, *, deployable=True, report_date=TODAY, overrides=None, drop=None, raw=None):
    """Write reports/paper_rules_family_validation_summary.json; ``overrides``
    maps variant key -> {sharpe, max_dd, dsr}."""
    overrides = overrides or {}
    variants, per_variant = {}, {}
    for key in VARIANTS:
        o = overrides.get(key, {})
        variants[key] = _variant_diag(key, sharpe=o.get("sharpe", 0.9), max_dd=o.get("max_dd", 0.12))
        per_variant[key] = {"sharpe_full": o.get("sharpe", 0.9), "dsr_family_trials": o.get("dsr", 0.99)}
    data = {
        "strategy_id": "paper_rules_family",
        "deployable": deployable,
        "pbo": 0.11,
        "dsr": 0.9996,
        "report_date": report_date.isoformat() if isinstance(report_date, date) else report_date,
        "paper_rules_diagnostics": {
            "selection_and_dsr": {"effective_trials": 14, "per_variant": per_variant},
            "variants": variants,
        },
    }
    if drop:
        drop(data)
    path = tmp_path / "paper_rules_family_validation_summary.json"
    path.write_text(raw if raw is not None else json.dumps(data), encoding="utf-8")
    return path


def _resolve(tmp_path, settings_obj=None, sid="main_pipeline"):
    return vo.resolve_validation(sid, settings_obj=settings_obj or _settings(),
                                 reports_dir=tmp_path, today=TODAY)


class TestVariantMatching:
    @pytest.mark.parametrize("key", [k for k, s in VARIANTS.items() if s.regime in ("raw", "calibrated")])
    def test_every_live_runnable_variant_round_trips(self, key):
        cfg = vo.live_paper_rules_config(_settings_for(VARIANTS[key]))
        assert vo.match_variant(cfg) == key

    def test_all_flags_off_is_v0(self):
        assert vo.match_variant(vo.live_paper_rules_config(_settings())) == "V0"

    def test_cooldown_ignored_while_atr_stop_off(self):
        cfg = vo.live_paper_rules_config(_settings(PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS=9))
        assert vo.match_variant(cfg) == "V0"

    def test_cooldown_matters_once_atr_stop_on(self):
        s = _settings_for(VARIANTS["V3R"])
        s.PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS = 9
        assert vo.match_variant(vo.live_paper_rules_config(s)) is None

    def test_reference_gates_never_match(self):
        regimes = {vo.live_paper_rules_config(_settings_for(s))["regime"] for s in VARIANTS.values()}
        assert regimes == {"raw", "calibrated"}

    def test_unmatched_config_is_unvalidated(self, tmp_path):
        _write(tmp_path)
        v = _resolve(tmp_path, _settings(PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY=4))
        assert v.deployable is False
        assert "matches no pre-registered variant" in v.reason


class TestVerdict:
    def test_passing_family_and_variant(self, tmp_path):
        _write(tmp_path)
        v = _resolve(tmp_path)
        assert v.deployable is True
        assert v.matched_variant == "V0"
        assert v.validated_by == "paper_rules_family"
        assert "variant V0" in v.reason and "14 trials" in v.reason

    def test_family_not_deployable(self, tmp_path):
        _write(tmp_path, deployable=False)
        v = _resolve(tmp_path)
        assert v.deployable is False and "deployable=False" in v.reason

    @pytest.mark.parametrize("override,needle", [
        ({"dsr": thr.DSR_MIN}, "DSR"),
        ({"sharpe": thr.NET_SHARPE_MIN}, "Sharpe"),
        ({"max_dd": thr.MAX_DRAWDOWN_MAX}, "MaxDD"),
    ])
    def test_family_passes_but_live_variant_fails_on_its_own(self, tmp_path, override, needle):
        # The core bug: family deployable=True says nothing about V0 itself.
        _write(tmp_path, overrides={"V0": override})
        v = _resolve(tmp_path)
        assert v.deployable is False
        assert "fails on its own" in v.reason and needle in v.reason

    def test_another_variant_failing_does_not_affect_v0(self, tmp_path):
        _write(tmp_path, overrides={"V3R": {"sharpe": 0.1}})
        assert _resolve(tmp_path).deployable is True

    def test_calibrated_variant_needs_matching_cell(self, tmp_path):
        _write(tmp_path)
        s = _settings_for(VARIANTS["V1"])
        assert _resolve(tmp_path, s).deployable is True
        s.HMM_CALIBRATION_TEMPERATURE = 2.0
        v = _resolve(tmp_path, s)
        assert v.deployable is False and "HMM_CALIBRATION_TEMPERATURE" in v.reason

    def test_sideways_weight_is_part_of_the_cell(self, tmp_path):
        _write(tmp_path)
        s = _settings_for(VARIANTS["V1"])
        s.HMM_SIDEWAYS_RISK_WEIGHT = 0.3
        v = _resolve(tmp_path, s)
        assert v.deployable is False and "HMM_SIDEWAYS_RISK_WEIGHT" in v.reason

    def test_raw_variant_ignores_calibration_settings(self, tmp_path):
        _write(tmp_path)
        assert _resolve(tmp_path, _settings(HMM_CALIBRATION_TEMPERATURE=3.0)).deployable is True


class TestFailClosed:
    def test_missing_file(self, tmp_path):
        v = _resolve(tmp_path)
        assert v.deployable is False and "not found" in v.reason

    def test_corrupt_file(self, tmp_path):
        _write(tmp_path, raw="{not json")
        v = _resolve(tmp_path)
        assert v.deployable is False and "unreadable" in v.reason

    def test_non_object_json(self, tmp_path):
        _write(tmp_path, raw="[1, 2]")
        assert _resolve(tmp_path).deployable is False

    def test_stale(self, tmp_path):
        _write(tmp_path, report_date=TODAY - timedelta(days=vo.DEFAULT_MAX_AGE_DAYS + 1))
        v = _resolve(tmp_path)
        assert v.deployable is False and "older than" in v.reason

    def test_exactly_max_age_is_fresh(self, tmp_path):
        _write(tmp_path, report_date=TODAY - timedelta(days=vo.DEFAULT_MAX_AGE_DAYS))
        assert _resolve(tmp_path).deployable is True

    @pytest.mark.parametrize("bad", [None, "", "not-a-date"])
    def test_bad_report_date(self, tmp_path, bad):
        _write(tmp_path, report_date=bad)
        assert _resolve(tmp_path).deployable is False

    def test_diagnostics_missing(self, tmp_path):
        _write(tmp_path, drop=lambda d: d.pop("paper_rules_diagnostics"))
        v = _resolve(tmp_path)
        assert v.deployable is False and "paper_rules_diagnostics missing" in v.reason

    def test_variant_diagnostics_missing(self, tmp_path):
        _write(tmp_path, drop=lambda d: d["paper_rules_diagnostics"]["variants"].pop("V0"))
        v = _resolve(tmp_path)
        assert v.deployable is False and "no diagnostics for variant V0" in v.reason

    def test_per_variant_dsr_missing(self, tmp_path):
        _write(tmp_path, drop=lambda d: d["paper_rules_diagnostics"]["selection_and_dsr"]["per_variant"].pop("V0"))
        v = _resolve(tmp_path)
        assert v.deployable is False and "dsr_family_trials" in v.reason

    @pytest.mark.parametrize("field", ["sharpe", "max_drawdown"])
    def test_nan_metric(self, tmp_path, field):
        def drop(d):
            d["paper_rules_diagnostics"]["variants"]["V0"]["headline"]["full"][field] = float("nan")
        _write(tmp_path, drop=drop)
        v = _resolve(tmp_path)
        assert v.deployable is False and field in v.reason

    def test_null_metric(self, tmp_path):
        def drop(d):
            d["paper_rules_diagnostics"]["variants"]["V0"]["headline"]["full"]["sharpe"] = None
        _write(tmp_path, drop=drop)
        assert _resolve(tmp_path).deployable is False

    def test_resolver_never_raises(self, tmp_path, monkeypatch):
        _write(tmp_path)
        monkeypatch.setattr(vo, "match_variant", lambda cfg: (_ for _ in ()).throw(RuntimeError("boom")))
        v = _resolve(tmp_path)
        assert v.deployable is False and "boom" in v.reason


class TestDisclosures:
    def test_earnings_blackout_disclosed(self, tmp_path):
        _write(tmp_path)
        v = _resolve(tmp_path, _settings(PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS=3))
        assert v.matched_variant == "V0"
        assert any("EARNINGS_BLACKOUT" in d for d in v.disclosures)
        assert "not replayed" in v.reason and "EARNINGS_BLACKOUT" in v.reason

    def test_probe_weight_disclosed(self, tmp_path):
        _write(tmp_path)
        v = _resolve(tmp_path, _settings(PAPER_PIPELINE_PROBE_WEIGHT=0.02))
        assert "PROBE_WEIGHT" in v.reason

    def test_no_disclosures_by_default(self, tmp_path):
        _write(tmp_path)
        v = _resolve(tmp_path)
        assert v.disclosures == () and "not replayed" not in v.reason


class TestOwnership:
    @pytest.mark.parametrize("sid", ["advisory", "composed", "flatten_on_kill", "mcp-agent", "agentic_dryrun", "x"])
    def test_other_sources_have_no_owner(self, tmp_path, sid):
        _write(tmp_path)
        v = _resolve(tmp_path, sid=sid)
        assert v.deployable is None and v.validated_by is None
        assert "no validation owner" in v.reason

    def test_default_reports_dir_is_repo_root_not_cwd(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        expected = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(vo.__file__))), "reports")
        assert str(vo.summary_path("paper_rules_family").parent) == expected


def _shipped_defaults():
    """The Settings FIELD defaults (what a fresh `git pull` runs), not the
    test-session singleton: conftest pins every shipped-on feature off."""
    import settings as settings_mod

    fields = settings_mod.Settings.model_fields
    keys = ("HMM_REGIME_CALIBRATION_ENABLED", "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY",
            "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR", "PAPER_PIPELINE_ATR_STOP_MULTIPLE",
            "PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS", "PAPER_PIPELINE_MAX_RUNUP_20D",
            "PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS", "PAPER_PIPELINE_PROBE_WEIGHT",
            "HMM_CALIBRATION_TEMPERATURE", "HMM_CALIBRATION_SMOOTHING_SESSIONS",
            "HMM_SIDEWAYS_RISK_WEIGHT")
    return SimpleNamespace(**{k: fields[k].default for k in keys})


class TestShippedDefaultsHaveAnOwner:
    """V3X (2026-11-21) is the variant that replays what #1249 ships; before
    it existed the shipped defaults matched no variant (always unvalidated)."""

    def test_shipped_defaults_resolve_to_v3x(self):
        cfg = vo.live_paper_rules_config(_shipped_defaults())
        assert cfg == {"regime": "calibrated", "entry_cap": 3, "sector_cap": 2,
                       "atr_stop_multiple": 2.5, "cooldown_days": 5, "max_runup_20d": 0.10}
        assert vo.match_variant(cfg) == "V3X"

    def test_report_without_v3x_fails_closed_naming_the_variant(self, tmp_path):
        _write(tmp_path, drop=lambda d: d["paper_rules_diagnostics"]["variants"].pop("V3X"))
        v = _resolve(tmp_path, _shipped_defaults())
        assert v.deployable is False and v.matched_variant == "V3X"
        assert "no diagnostics for variant V3X" in v.reason

    def test_passing_v3x_at_the_shipped_cell_is_deployable_with_blackout_disclosed(self, tmp_path):
        _write(tmp_path)
        v = _resolve(tmp_path, _shipped_defaults())
        assert v.deployable is True and v.matched_variant == "V3X"
        assert any("EARNINGS_BLACKOUT" in d for d in v.disclosures)

    def test_failing_v3x_is_not_rescued_by_the_family(self, tmp_path):
        _write(tmp_path, overrides={"V3X": {"dsr": 0.5}})
        v = _resolve(tmp_path, _shipped_defaults())
        assert v.deployable is False and v.matched_variant == "V3X"

    def test_v3x_validated_at_another_calibration_cell_is_unvalidated(self, tmp_path):
        _write(tmp_path)
        s = _shipped_defaults()
        s.HMM_CALIBRATION_TEMPERATURE = 2.0
        v = _resolve(tmp_path, s)
        assert v.deployable is False and "live calibration differs" in v.reason
