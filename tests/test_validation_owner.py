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
    """The calibration cell the shipped field defaults validate at (T, k, w, F)."""
    from settings import Settings
    f = Settings.model_fields
    return {"T": float(f["HMM_CALIBRATION_TEMPERATURE"].default),
            "k": int(f["HMM_CALIBRATION_SMOOTHING_SESSIONS"].default),
            "w": float(f["HMM_SIDEWAYS_RISK_WEIGHT"].default),
            "F": float(f["HMM_CALIBRATION_TRANSITION_FLOOR"].default)}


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
            "HMM_SIDEWAYS_RISK_WEIGHT", "HMM_CALIBRATION_TRANSITION_FLOOR")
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

    def test_shipped_defaults_pass_on_the_real_layout(self, tmp_path):
        # The case #1254 could never reach on real reports.
        _write(tmp_path)
        assert not json.loads((tmp_path / "paper_rules_family_validation_summary.json")
                              .read_text()).get("paper_rules_diagnostics")
        v = _resolve(tmp_path, _shipped_defaults())
        assert v.deployable is True and v.matched_variant == "V3X"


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
