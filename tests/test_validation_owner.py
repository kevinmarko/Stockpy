"""execution/validation_owner.py: which validation covers an order, and does it pass.

Fixtures mirror the real files written by scripts/refresh_validations.py: the
harness summary (no diagnostics inside it) plus the
``paper_rules_family_paper_rules_diagnostics.json`` side report. ``layout="embedded"``
keeps the older embedded-key shape, which the reader still accepts.
TestWriterReaderContract drives the real writer, so the fixture can't drift
from it again.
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


def _shipped_cell():
    """The calibration cell the shipped field defaults validate at (T, k, w, F, C, E)."""
    from regime.hmm_regime import credit_input_id, ensemble_id
    from settings import Settings
    f = Settings.model_fields
    return {"T": float(f["HMM_CALIBRATION_TEMPERATURE"].default),
            "k": int(f["HMM_CALIBRATION_SMOOTHING_SESSIONS"].default),
            "w": float(f["HMM_SIDEWAYS_RISK_WEIGHT"].default),
            "F": float(f["HMM_CALIBRATION_TRANSITION_FLOOR"].default),
            "C": credit_input_id(f["HMM_CREDIT_SPREAD_FEATURE_ENABLED"].default,
                                 f["HMM_CREDIT_SPREAD_SERIES"].default),
            "E": ensemble_id(f["HMM_ENSEMBLE_SEEDS"].default_factory(),
                             f["HMM_ENSEMBLE_WINDOW_DAYS"].default_factory())}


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
        HMM_CALIBRATION_TEMPERATURE=_shipped_cell()["T"],
        HMM_CALIBRATION_SMOOTHING_SESSIONS=_shipped_cell()["k"],
        HMM_SIDEWAYS_RISK_WEIGHT=_shipped_cell()["w"],
        HMM_CALIBRATION_TRANSITION_FLOOR=_shipped_cell()["F"],
        HMM_CREDIT_SPREAD_FEATURE_ENABLED=True,
        HMM_CREDIT_SPREAD_SERIES="BAA10Y",
        HMM_ENSEMBLE_SEEDS=[42, 1, 2],
        HMM_ENSEMBLE_WINDOW_DAYS=[504, 730],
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
        "calibration_cell": _shipped_cell() if spec.regime == "calibrated" else None,
        "headline": {"full": {"n_days": 1500, "span": "x", "sharpe": sharpe,
                              "max_drawdown": max_dd, "total_return": 0.4},
                     "from_2025": {}},
    }


SPAN = ("2007-01-04", "2026-11-20")


def _write(tmp_path, *, deployable=True, report_date=TODAY, overrides=None, drop=None, raw=None,
           layout="side", side_span=SPAN, summary_span=SPAN):
    """Write the family summary and, in the real ``layout="side"``, the
    diagnostics side report (``replay_span=side_span``; the summary gets
    ``start_date``/``end_date`` from ``summary_span``; ``None`` leaves a span
    out). ``drop`` edits the combined dict before it is split, so
    ``d["paper_rules_diagnostics"]`` addresses the diagnostics in either
    layout. ``overrides`` maps variant key -> {sharpe, max_dd, dsr}."""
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
    if summary_span is not None:
        data["start_date"], data["end_date"] = summary_span
    if drop:
        drop(data)
    if layout == "side" and "paper_rules_diagnostics" in data:
        side = data.pop("paper_rules_diagnostics")
        if side_span is not None:
            side["replay_span"] = list(side_span)
        vo.diagnostics_path("paper_rules_family", tmp_path).write_text(json.dumps(side), encoding="utf-8")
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

    def test_transition_floor_is_part_of_the_cell(self, tmp_path):
        _write(tmp_path)
        s = _settings_for(VARIANTS["V1"])
        s.HMM_CALIBRATION_TRANSITION_FLOOR = 0.10
        v = _resolve(tmp_path, s)
        assert v.deployable is False and "HMM_CALIBRATION_TRANSITION_FLOOR" in v.reason

    def test_cell_without_floor_counts_as_floor_zero(self, tmp_path):
        """A run from before the floor existed was replayed at floor 0: it
        validates a live floor of 0 and never a live floor > 0."""
        def _drop_f(d):
            for diag in d["paper_rules_diagnostics"]["variants"].values():
                if diag.get("calibration_cell"):
                    diag["calibration_cell"].pop("F")
        _write(tmp_path, drop=_drop_f)
        s = _settings_for(VARIANTS["V1"])
        assert s.HMM_CALIBRATION_TRANSITION_FLOOR > 0
        v = _resolve(tmp_path, s)
        assert v.deployable is False and "HMM_CALIBRATION_TRANSITION_FLOOR" in v.reason
        s.HMM_CALIBRATION_TRANSITION_FLOOR = 0.0
        assert _resolve(tmp_path, s).deployable is True

    def test_missing_live_floor_fails_closed(self, tmp_path):
        """A settings object without the floor is unreadable, never floor 0."""
        def _drop_f(d):
            for diag in d["paper_rules_diagnostics"]["variants"].values():
                if diag.get("calibration_cell"):
                    diag["calibration_cell"].pop("F")
        _write(tmp_path, drop=_drop_f)
        s = _settings_for(VARIANTS["V1"])
        del s.HMM_CALIBRATION_TRANSITION_FLOOR
        v = _resolve(tmp_path, s)
        assert v.deployable is False and "unreadable" in v.reason

    def test_credit_series_is_part_of_the_cell(self, tmp_path):
        _write(tmp_path)
        s = _settings_for(VARIANTS["V1"])
        assert _resolve(tmp_path, s).deployable is True
        s.HMM_CREDIT_SPREAD_SERIES = "BAMLH0A0HYM2"
        v = _resolve(tmp_path, s)
        assert v.deployable is False and "HMM credit input=BAMLH0A0HYM2" in v.reason

    def test_credit_feature_off_reads_as_none(self, tmp_path):
        _write(tmp_path)
        s = _settings_for(VARIANTS["V1"])
        s.HMM_CREDIT_SPREAD_FEATURE_ENABLED = False
        v = _resolve(tmp_path, s)
        assert v.deployable is False and "HMM credit input=none" in v.reason

    def test_cell_without_credit_counts_as_hy_oas(self, tmp_path):
        """A run from before the series choice was replayed on HY OAS: it
        validates live HY OAS and never the BAA10Y default."""
        def _drop_c(d):
            for diag in d["paper_rules_diagnostics"]["variants"].values():
                if diag.get("calibration_cell"):
                    diag["calibration_cell"].pop("C")
        _write(tmp_path, drop=_drop_c)
        s = _settings_for(VARIANTS["V1"])
        v = _resolve(tmp_path, s)
        assert v.deployable is False and "validated C=BAMLH0A0HYM2" in v.reason
        s.HMM_CREDIT_SPREAD_SERIES = "BAMLH0A0HYM2"
        assert _resolve(tmp_path, s).deployable is True

    def test_missing_live_credit_series_fails_closed(self, tmp_path):
        _write(tmp_path)
        s = _settings_for(VARIANTS["V1"])
        del s.HMM_CREDIT_SPREAD_SERIES
        v = _resolve(tmp_path, s)
        assert v.deployable is False and "unreadable" in v.reason

    @pytest.mark.parametrize("flag,series", [(True, "BAA10Y"), (True, "BAMLH0A0HYM2"), (False, "BAA10Y")])
    def test_inline_rule_matches_credit_input_id(self, tmp_path, flag, series):
        """validation_owner re-states regime.hmm_regime.credit_input_id inline
        (to stay free of hmmlearn); a cell recorded with that function must
        validate the same live settings."""
        from regime.hmm_regime import credit_input_id

        cid = credit_input_id(flag, series)
        def _set_c(d):
            for diag in d["paper_rules_diagnostics"]["variants"].values():
                if diag.get("calibration_cell"):
                    diag["calibration_cell"]["C"] = cid
        _write(tmp_path, drop=_set_c)
        s = _settings_for(VARIANTS["V1"])
        s.HMM_CREDIT_SPREAD_FEATURE_ENABLED = flag
        s.HMM_CREDIT_SPREAD_SERIES = series
        assert _resolve(tmp_path, s).deployable is True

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
        assert v.deployable is False
        assert "paper_rules_family_paper_rules_diagnostics.json not found" in v.reason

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
            "HMM_SIDEWAYS_RISK_WEIGHT", "HMM_CALIBRATION_TRANSITION_FLOOR",
            "HMM_CREDIT_SPREAD_FEATURE_ENABLED", "HMM_CREDIT_SPREAD_SERIES")
    out = SimpleNamespace(**{k: fields[k].default for k in keys})
    out.HMM_ENSEMBLE_SEEDS = fields["HMM_ENSEMBLE_SEEDS"].default_factory()
    out.HMM_ENSEMBLE_WINDOW_DAYS = fields["HMM_ENSEMBLE_WINDOW_DAYS"].default_factory()
    return out


def _v3x_live():
    """Live settings that replay as V3X, set explicitly: the shipped field
    defaults (calibration cell, ensemble) with V3X's own rules from
    ``VARIANTS["V3X"]`` and the 5-day earnings blackout that shipped with it.
    Since S3 amendment 8 (2026-11-25) the shipped defaults are the uncapped
    S3 control and no longer match V3X, so the V3X tests pin these values
    instead of reading the defaults."""
    spec = VARIANTS["V3X"]
    s = _shipped_defaults()
    s.HMM_REGIME_CALIBRATION_ENABLED = spec.regime == "calibrated"
    s.PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY = spec.entry_cap
    s.PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR = spec.sector_cap
    s.PAPER_PIPELINE_ATR_STOP_MULTIPLE = spec.atr_stop_multiple
    s.PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS = spec.cooldown_days
    s.PAPER_PIPELINE_MAX_RUNUP_20D = spec.max_runup_20d
    s.PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS = 5
    return s


class TestShippedNoCapsDefaultsAreUnvalidated:
    """S3 amendment 8 ships the no-caps control (entry/sector/run-up caps 0,
    stop cooldown 0, earnings blackout 0, ATR stop 2.5). No pre-registered
    replay variant models that config yet, so the owner must say so and fail
    closed, never borrow a neighbouring variant's verdict."""

    def test_shipped_defaults_are_the_no_caps_config(self):
        cfg = vo.live_paper_rules_config(_shipped_defaults())
        assert cfg == {"regime": "calibrated", "entry_cap": 0, "sector_cap": 0,
                       "atr_stop_multiple": 2.5, "cooldown_days": 0, "max_runup_20d": 0.0}
        assert vo.match_variant(cfg) is None

    def test_shipped_defaults_fail_closed_as_unmatched_even_with_a_passing_report(self, tmp_path):
        _write(tmp_path)  # a family report where every variant, V3X included, passes
        v = _resolve(tmp_path, _shipped_defaults())
        assert v.deployable is False
        assert v.matched_variant is None
        assert "matches no pre-registered variant" in v.reason and "(unvalidated)" in v.reason

    def test_shipped_defaults_fail_closed_with_no_report_at_all(self, tmp_path):
        v = _resolve(tmp_path, _shipped_defaults())
        assert v.deployable is False and v.matched_variant is None
        assert "matches no pre-registered variant" in v.reason


class TestV3XHasAnOwner:
    """V3X (2026-11-21) replays the caps+stop+run-up config #1249 shipped. It is
    no longer the shipped default (S3 amendment 8), so these tests set V3X's
    settings explicitly (``_v3x_live``)."""

    def test_v3x_settings_resolve_to_v3x(self):
        cfg = vo.live_paper_rules_config(_v3x_live())
        assert cfg == {"regime": "calibrated", "entry_cap": 3, "sector_cap": 2,
                       "atr_stop_multiple": 2.5, "cooldown_days": 5, "max_runup_20d": 0.10}
        assert vo.match_variant(cfg) == "V3X"

    def test_report_without_v3x_fails_closed_naming_the_variant(self, tmp_path):
        _write(tmp_path, drop=lambda d: d["paper_rules_diagnostics"]["variants"].pop("V3X"))
        v = _resolve(tmp_path, _v3x_live())
        assert v.deployable is False and v.matched_variant == "V3X"
        assert "no diagnostics for variant V3X" in v.reason

    def test_passing_v3x_at_the_shipped_cell_is_deployable_with_blackout_disclosed(self, tmp_path):
        _write(tmp_path)
        v = _resolve(tmp_path, _v3x_live())
        assert v.deployable is True and v.matched_variant == "V3X"
        assert any("EARNINGS_BLACKOUT" in d for d in v.disclosures)

    def test_failing_v3x_is_not_rescued_by_the_family(self, tmp_path):
        _write(tmp_path, overrides={"V3X": {"dsr": 0.5}})
        v = _resolve(tmp_path, _v3x_live())
        assert v.deployable is False and v.matched_variant == "V3X"

    def test_v3x_validated_at_another_calibration_cell_is_unvalidated(self, tmp_path):
        _write(tmp_path)
        s = _v3x_live()
        s.HMM_CALIBRATION_TEMPERATURE = 2.0
        v = _resolve(tmp_path, s)
        assert v.deployable is False and "live calibration differs" in v.reason


class TestDiagnosticsSideReport:
    """The real layout (2026-11-23 fix): the harness writes the summary and
    refresh_validations writes the diagnostics to a side report. The owner
    reads the side report, and only when it is from the summary's own run."""

    def test_unreadable_side_report_fails_closed(self, tmp_path):
        _write(tmp_path)
        vo.diagnostics_path("paper_rules_family", tmp_path).write_text("{not json", encoding="utf-8")
        v = _resolve(tmp_path)
        assert v.deployable is False and "unreadable" in v.reason

    def test_side_report_from_another_run_fails_closed_naming_both_spans(self, tmp_path):
        _write(tmp_path, side_span=("2007-01-04", "2026-10-30"))
        v = _resolve(tmp_path)
        assert v.deployable is False and "different run" in v.reason
        assert "2026-10-30" in v.reason and "2026-11-20" in v.reason

    @pytest.mark.parametrize("kw", [{"side_span": None}, {"summary_span": None}])
    def test_unconfirmable_pairing_fails_closed(self, tmp_path, kw):
        _write(tmp_path, **kw)
        v = _resolve(tmp_path)
        assert v.deployable is False and "cannot confirm" in v.reason

    def test_timestamp_suffix_on_summary_dates_still_pairs(self, tmp_path):
        _write(tmp_path, summary_span=("2007-01-04T00:00:00", "2026-11-20T00:00:00"))
        assert _resolve(tmp_path).deployable is True

    def test_embedded_layout_still_read(self, tmp_path):
        _write(tmp_path, layout="embedded")
        assert not vo.diagnostics_path("paper_rules_family", tmp_path).exists()
        assert _resolve(tmp_path).deployable is True

    def test_embedded_key_wins_over_a_side_report(self, tmp_path):
        _write(tmp_path, layout="embedded", overrides={"V0": {"sharpe": 0.1}})
        vo.diagnostics_path("paper_rules_family", tmp_path).write_text("{not json", encoding="utf-8")
        v = _resolve(tmp_path)
        assert v.deployable is False and "unreadable" not in v.reason

    def test_v3x_settings_pass_on_the_real_layout(self, tmp_path):
        # The case #1254 could never reach on real reports.
        _write(tmp_path)
        assert not json.loads((tmp_path / "paper_rules_family_validation_summary.json")
                              .read_text()).get("paper_rules_diagnostics")
        v = _resolve(tmp_path, _v3x_live())
        assert v.deployable is True and v.matched_variant == "V3X"


#: ``headline.active_span`` as ``prr.active_span_metrics`` writes it (a V3X-like replay
#: that could only trade from mid-2024), and the clause the owner renders from it.
ACTIVE_SPAN = {"first_active_date": "2024-06-06", "active_days": 619, "total_days": 5004,
               "active_share": 619 / 5004, "sharpe": 0.2552, "max_drawdown": 0.07, "total_return": 0.21}
ACTIVE_CLAUSE = "; replay active span 619 of 5004 days since 2024-06-06, active-span Sharpe 0.255"
UNAVAILABLE_CLAUSE = "; replay active span 619 of 5004 days since 2024-06-06, active-span Sharpe unavailable"
_ABSENT = object()


def _span(**over):
    """``ACTIVE_SPAN`` with fields replaced; ``_ABSENT`` removes a key."""
    out = {**ACTIVE_SPAN, **over}
    return {k: v for k, v in out.items() if v is not _ABSENT}


def _active(variant, span):
    """A ``_write(drop=...)`` hook that sets ``headline.active_span`` of ``variant``."""
    def drop(d):
        d["paper_rules_diagnostics"]["variants"][variant]["headline"]["active_span"] = span
    return drop


#: variant -> the live settings that resolve to it (V3X = what #1249 shipped).
_LIVE = {"V0": _settings, "V3X": _v3x_live}
_ACTIVE_KEYS = ("active_days", "total_days", "first_active_date", "active_span_sharpe")


def _baseline_and_with_span(tmp_path, span, variant="V3X", **write_kw):
    """The same fixture resolved WITHOUT and then WITH ``headline.active_span = span``."""
    live = _LIVE[variant]()
    _write(tmp_path, **write_kw)
    base = _resolve(tmp_path, live)
    _write(tmp_path, drop=_active(variant, span), **write_kw)
    return base, _resolve(tmp_path, live)


def _assert_only_the_clause_differs(base, got, clause):
    assert got.deployable is base.deployable
    assert (got.validated_by, got.matched_variant) == (base.validated_by, base.matched_variant)
    assert got.disclosures == base.disclosures
    assert clause in got.reason
    # Remove the clause and what is left is the baseline text, failures and all.
    assert got.reason.replace(clause, "", 1) == base.reason
    assert {k: got.metrics[k] for k in base.metrics} == dict(base.metrics)


#: Failing V3X fixtures: each threshold alone, and all three together.
_FAILING = {
    "dsr": {"dsr": thr.DSR_MIN},
    "sharpe": {"sharpe": thr.NET_SHARPE_MIN},
    "max_dd": {"max_dd": thr.MAX_DRAWDOWN_MAX},
    "all_three": {"dsr": 0.5, "sharpe": 0.1, "max_dd": 0.35},
}


class TestActiveSpanDisclosure:
    """``headline.active_span`` is disclosed in the verdict reason and metrics and never
    judged: ``deployable`` and the failure text are those of the same report without it."""

    @pytest.mark.parametrize("failing", list(_FAILING))
    @pytest.mark.parametrize("active_sharpe", [0.2552, 3.0, -1.0])
    def test_failing_v3x_is_unchanged_but_for_the_clause(self, tmp_path, failing, active_sharpe):
        base, got = _baseline_and_with_span(tmp_path, _span(sharpe=active_sharpe),
                                            overrides={"V3X": _FAILING[failing]})
        assert base.deployable is False and "which fails on its own" in base.reason
        _assert_only_the_clause_differs(base, got, ACTIVE_CLAUSE.replace("0.255", f"{active_sharpe:.3f}"))
        # The clause sits before the unreplayed-settings suffix, after the failure list.
        assert got.reason.index("fails on its own") < got.reason.index("replay active span") \
            < got.reason.index(" | not replayed")

    def test_failing_reason_is_exactly_the_baseline_plus_the_clause_without_other_disclosures(self, tmp_path):
        base, got = _baseline_and_with_span(tmp_path, _span(), variant="V0",
                                            overrides={"V0": _FAILING["all_three"]})
        assert base.deployable is False and got.deployable is False
        assert "Sharpe=0.100" in base.reason and "MaxDD=35.0%" in base.reason and "DSR(14 trials)=0.500" in base.reason
        assert got.reason == base.reason + ACTIVE_CLAUSE

    @pytest.mark.parametrize("variant", ["V0", "V3X"])
    @pytest.mark.parametrize("active_sharpe", [0.2552, 3.0, -2.0])
    def test_passing_fixture_stays_deployable_with_the_clause(self, tmp_path, variant, active_sharpe):
        # A bad (even negative) active-span Sharpe cannot sink a variant that passes in full.
        base, got = _baseline_and_with_span(tmp_path, _span(sharpe=active_sharpe), variant=variant)
        assert base.deployable is True and got.deployable is True
        assert got.matched_variant == variant
        _assert_only_the_clause_differs(base, got, ACTIVE_CLAUSE.replace("0.255", f"{active_sharpe:.3f}"))

    def test_passing_reason_is_exactly_the_baseline_plus_the_clause_without_other_disclosures(self, tmp_path):
        base, got = _baseline_and_with_span(tmp_path, _span(), variant="V0")
        assert base.disclosures == () and got.reason == base.reason + ACTIVE_CLAUSE

    def test_embedded_layout_carries_the_disclosure_too(self, tmp_path):
        _write(tmp_path, layout="embedded", drop=_active("V0", _span()))
        v = _resolve(tmp_path)
        assert v.deployable is True and ACTIVE_CLAUSE in v.reason

    @pytest.mark.parametrize("failing", [False, True])
    @pytest.mark.parametrize("bad", [None, float("nan"), float("inf"), float("-inf"), "not-a-number", _ABSENT])
    def test_unavailable_sharpe_is_said_so_never_zero(self, tmp_path, failing, bad):
        kw = {"overrides": {"V3X": _FAILING["sharpe"]}} if failing else {}
        base, got = _baseline_and_with_span(tmp_path, _span(sharpe=bad), **kw)
        assert got.deployable is (not failing)
        _assert_only_the_clause_differs(base, got, UNAVAILABLE_CLAUSE)
        assert "0.000" not in got.reason and "active-span Sharpe 0" not in got.reason
        assert "inf" not in got.reason.lower() and "nan" not in got.reason.lower()
        assert got.metrics["active_span_sharpe"] is None  # None, not 0.0 and not NaN
        assert got.metrics["active_days"] == 619

    # What active_span_metrics writes when there is no non-zero return at all.
    NEVER_TRADED = {"first_active_date": None, "active_days": None, "total_days": 5004, "active_share": None,
                    "sharpe": None, "max_drawdown": None, "total_return": None}

    @pytest.mark.parametrize("failing", [False, True])
    def test_never_traded_shape_gets_the_never_traded_clause(self, tmp_path, failing):
        kw = {"overrides": {"V3X": _FAILING["dsr"]}} if failing else {}
        base, got = _baseline_and_with_span(tmp_path, dict(self.NEVER_TRADED), **kw)
        clause = "; the replay never traded in its 5004 days"
        assert got.deployable is (not failing)
        _assert_only_the_clause_differs(base, got, clause)
        assert "never traded" in got.reason and "active-span Sharpe" not in got.reason
        assert got.metrics["total_days"] == 5004 and got.metrics["active_days"] == 0
        assert "first_active_date" not in got.metrics and "active_span_sharpe" not in got.metrics

    @pytest.mark.parametrize("bad", [
        ["a", "list"], "a string", 7, 1.5, True, None, [], {},
        {"total_days": 0}, {"total_days": -3}, {"total_days": None}, {"total_days": float("nan")},
        {"total_days": "n/a"}, {"first_active_date": "2024-06-06", "active_days": 619},
        # active days reported but no first date: malformed, NOT "never traded"
        {"total_days": 5004, "active_days": 300, "sharpe": 0.5},
        # a first date without active days: malformed too
        {"total_days": 5004, "first_active_date": "2024-06-06", "sharpe": 0.5},
    ])
    @pytest.mark.parametrize("failing", [False, True])
    def test_malformed_active_span_adds_no_clause_and_changes_nothing(self, tmp_path, failing, bad):
        kw = {"overrides": {"V3X": _FAILING["max_dd"]}} if failing else {}
        base, got = _baseline_and_with_span(tmp_path, bad, **kw)
        assert got.deployable is (not failing)
        assert got.reason == base.reason and got.metrics == base.metrics
        assert got.disclosures == base.disclosures
        assert "replay active" not in got.reason and "never traded" not in got.reason
        assert not any(k in got.metrics for k in _ACTIVE_KEYS)

    @pytest.mark.parametrize("headline", ["not a mapping", ["x"], 3])
    def test_malformed_headline_never_crashes_the_disclosure(self, headline):
        assert vo._active_span_disclosure({"headline": headline}) == ("", {})
        assert vo._active_span_disclosure({}) == ("", {})

    def test_report_without_the_key_is_an_older_report_with_no_clause(self, tmp_path):
        _write(tmp_path)
        v = _resolve(tmp_path, _v3x_live())
        assert v.deployable is True
        assert "replay active" not in v.reason and "never traded" not in v.reason

    # -- verdict.metrics ------------------------------------------------------------

    def test_metrics_carry_the_active_span_keys_when_present(self, tmp_path):
        base, got = _baseline_and_with_span(tmp_path, _span())
        assert got.metrics["active_days"] == 619 and got.metrics["total_days"] == 5004
        assert got.metrics["first_active_date"] == "2024-06-06"
        assert got.metrics["active_span_sharpe"] == pytest.approx(0.2552, abs=1e-12)
        # The judged numbers are still the full-sample ones, never the active span's.
        assert got.metrics["sharpe"] == pytest.approx(0.9, abs=1e-12) == base.metrics["sharpe"]
        assert got.metrics["max_drawdown"] == pytest.approx(0.12, abs=1e-12)

    def test_metrics_lack_the_active_span_keys_when_absent(self, tmp_path):
        _write(tmp_path)
        v = _resolve(tmp_path, _v3x_live())
        assert not any(k in v.metrics for k in _ACTIVE_KEYS)
        assert {"sharpe", "max_drawdown", "dsr_family_trials", "effective_trials",
                "family_pbo", "family_dsr", "report_date"} <= set(v.metrics)

    def test_metrics_are_present_on_the_failure_path_too(self, tmp_path):
        _, got = _baseline_and_with_span(tmp_path, _span(), overrides={"V3X": _FAILING["all_three"]})
        assert got.deployable is False
        assert got.metrics["active_days"] == 619 and got.metrics["first_active_date"] == "2024-06-06"

    def test_non_finite_full_sample_sharpe_still_fails_closed_with_the_span_present(self, tmp_path):
        def nan_sharpe(d):
            d["paper_rules_diagnostics"]["variants"]["V3X"]["headline"]["full"]["sharpe"] = float("nan")
        _write(tmp_path, drop=lambda d: (nan_sharpe(d), _active("V3X", _span())(d)))
        v = _resolve(tmp_path, _v3x_live())
        assert v.deployable is False and "sharpe" in v.reason and "missing or non-finite" in v.reason
        assert v.metrics["sharpe"] is None  # the full-sample NaN is not replaced by the active-span number

    # -- producer -> consumer -------------------------------------------------------

    def test_owner_reads_what_active_span_metrics_writes(self, tmp_path):
        """Feed the REAL ``prr.active_span_metrics`` output (through JSON) to the owner."""
        import numpy as np
        import pandas as pd

        from validation import paper_rules_replay as prr

        idx = pd.bdate_range("2020-01-01", periods=400)
        vals = np.random.RandomState(2).normal(0.0008, 0.01, len(idx))
        vals[:150] = 0.0
        traded = prr.active_span_metrics(pd.Series(vals, index=idx))
        flat = prr.active_span_metrics(pd.Series(0.0, index=idx))

        _write(tmp_path, drop=_active("V3X", traded))
        v = _resolve(tmp_path, _v3x_live())
        assert v.deployable is True
        assert (f"; replay active span 250 of 400 days since {idx[150].date()}, "
                f"active-span Sharpe {traded['sharpe']:.3f}") in v.reason

        _write(tmp_path, drop=_active("V3X", flat))
        v = _resolve(tmp_path, _v3x_live())
        assert v.deployable is True and "; the replay never traded in its 400 days" in v.reason


class TestWriterReaderContract:
    """Drive the REAL writer (scripts.refresh_validations.run_validations with
    the real StrategyValidationHarness) and check the owner can read what it
    wrote. The deployability numbers on synthetic data are arbitrary, so this
    checks the file contract only: where the diagnostics land and that the
    side report pairs with the summary."""

    def test_owner_reads_what_refresh_validations_writes(self, tmp_path):
        from unittest.mock import patch

        import numpy as np
        import pandas as pd

        import scripts.refresh_validations as rv

        tickers = ["AAA", "BBB", "CCC"]
        idx = pd.bdate_range(end="2024-12-31", periods=400)
        rng = np.random.default_rng(11)
        closes = pd.DataFrame({t: 100 * np.cumprod(1 + rng.normal(4e-4, 0.01, len(idx))) for t in tickers},
                              index=idx)
        diagnostics = {
            "replay_span": [str(idx[0].date()), str(idx[-1].date())],
            "selection_and_dsr": {"effective_trials": 15, "per_variant": {"V3X": {"dsr_family_trials": 0.99}}},
            "variants": {"V3X": _variant_diag("V3X")},
        }

        def adapter(closes_df, _shares):
            returns = {f"trial_{i}": pd.Series(rng.normal(3e-4 * (i + 1), 0.01, len(idx)), index=idx)
                       for i in range(3)}
            X = pd.DataFrame({"exposure": np.ones(len(idx))}, index=idx)
            y = closes_df.pct_change().mean(axis=1).fillna(0.0)
            return X, y, rv._paper_rules_strategy_fn(returns, diagnostics)

        with (
            patch.object(rv, "STRATEGY_REGISTRY", {"paper_rules_family": (adapter, 0.0, tickers)}),
            patch.object(rv, "_download_closes", return_value=closes),
        ):
            results = rv.run_validations(strategies=["paper_rules_family"], output_dir=tmp_path,
                                         n_cpcv_splits=4, n_test_splits=2)

        assert "error" not in results["paper_rules_family"], results["paper_rules_family"]
        summary = json.loads(vo.summary_path("paper_rules_family", tmp_path).read_text())
        # Where the writer actually puts things -- the fact #1254's fixture got wrong.
        assert "paper_rules_diagnostics" not in summary
        assert vo.diagnostics_path("paper_rules_family", tmp_path).exists()
        diag, err = vo._load_paper_rules_diagnostics(summary, tmp_path)
        assert err is None, err
        assert "V3X" in diag["variants"]


class TestEnsembleCell:
    """The calibration cell's "E" (fit ensemble, 2026-11-23)."""

    def _verdict(self, tmp_path, cell_over, **settings_over):
        cell = dict(_shipped_cell())
        cell.update(cell_over)
        for k in [k for k, v in cell_over.items() if v is _DROP]:
            del cell[k]
        diag = {"calibration_cell": cell}
        return vo._calibration_mismatch(diag, _settings(**settings_over))

    def test_inline_rule_matches_ensemble_id(self):
        from regime.hmm_regime import ensemble_id
        for seeds, wins in (([42, 1, 2], [504, 730]), ([42], [504]), ([7, 3], [900, 400])):
            assert vo._live_ensemble_id(SimpleNamespace(HMM_ENSEMBLE_SEEDS=seeds,
                                                         HMM_ENSEMBLE_WINDOW_DAYS=wins)) == ensemble_id(seeds, wins)

    def test_matching_ensemble_passes(self, tmp_path):
        assert self._verdict(tmp_path, {}) is None

    def test_ensemble_mismatch_is_unvalidated(self, tmp_path):
        reason = self._verdict(tmp_path, {"E": "s42|w504"})
        assert "HMM ensemble=s1,2,42|w504,730 (validated E=s42|w504)" in reason

    def test_missing_e_counts_as_the_legacy_single_fit(self, tmp_path):
        assert "validated E=s42|w504" in self._verdict(tmp_path, {"E": _DROP})
        assert self._verdict(tmp_path, {"E": _DROP}, HMM_ENSEMBLE_SEEDS=[42], HMM_ENSEMBLE_WINDOW_DAYS=[504]) is None

    @pytest.mark.parametrize("over", [{"HMM_ENSEMBLE_SEEDS": []}, {"HMM_ENSEMBLE_WINDOW_DAYS": None},
                                      {"HMM_ENSEMBLE_SEEDS": ["42"]}])
    def test_unreadable_live_ensemble_fails_closed(self, tmp_path, over):
        assert "unreadable" in self._verdict(tmp_path, {}, **over)

    def test_unreadable_cell_e_fails_closed(self, tmp_path):
        assert "unreadable" in self._verdict(tmp_path, {"E": 7})


_DROP = object()


def test_paper_regime_rules_from_a_rule_study_adoption_are_unreplayed():
    """Stage 3: an adopted paper regime floor or veto is a rule the replay never
    modelled, so it must make the live config unvalidated, never "validated"."""
    base = dict(PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS=0, PAPER_PIPELINE_PROBE_WEIGHT=0.0)
    assert vo.unreplayed_settings(SimpleNamespace(**base)) == []
    floor = vo.unreplayed_settings(SimpleNamespace(**base, PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER=0.5))
    assert len(floor) == 1 and "PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER" in floor[0]
    veto = vo.unreplayed_settings(SimpleNamespace(**base, PAPER_PIPELINE_REGIME_VETO_ENABLED=True))
    assert len(veto) == 1 and "PAPER_PIPELINE_REGIME_VETO_ENABLED" in veto[0]
