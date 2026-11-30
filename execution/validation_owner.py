"""Which validation covers an order's strategy, and does it pass?

One resolver for both consumers of the deployability verdict:

* ``scripts/preflight_check.py::check_validation_reports`` (the go-live gate),
  which judges the strategy that actually places orders instead of every
  research entry in ``STRATEGY_REGISTRY``;
* ``execution/risk_gate.py::minimum_validation_check`` through
  ``RiskContext.validation_reports``, which ``main_orchestrator`` fills only
  when ``settings.RISK_GATE_VALIDATION_OWNER_ENABLED`` (default off).

``main_pipeline`` is covered by the paper-rules replay
(``validation/paper_rules_replay.py``). The family entry's
``deployable=True`` only says SOME of its nine variants survives the
multiple-testing correction; it says nothing about the configuration that
is live. So the live settings are matched to one pre-registered variant, and
the verdict is True only when BOTH hold:

1. ``reports/paper_rules_family_validation_summary.json`` is
   ``deployable=True`` and at most ``max_age_days`` old (the family-level
   PBO/DSR verdict); and
2. the matched variant's own numbers in the run's paper-rules diagnostics
   clear the single-variant gates. ``scripts/refresh_validations.py`` writes
   those to the side report
   ``reports/paper_rules_family_paper_rules_diagnostics.json`` (the harness
   writes the summary itself and never embeds them); a summary that does
   carry an embedded ``paper_rules_diagnostics`` mapping is read first. The
   side report must come from the same run: its ``replay_span`` must equal
   the summary's ``[start_date, end_date]``, else the verdict fails closed.
   The gates: its DSR
   deflated for the family's effective trials
   (``selection_and_dsr.per_variant[V].dsr_family_trials``) > DSR_MIN, and
   its full-sample headline Sharpe > NET_SHARPE_MIN and max drawdown <
   MAX_DRAWDOWN_MAX. PBO is a family statistic and is judged in (1).

The judged Sharpe/MaxDD basis is the variant's FULL-sample headline, never the
harness's CPCV mean-OOS numbers: those average only the CPCV paths with a finite
Sharpe, and a variant that could not trade for most of the replay (no point-in-time
regime reading) is flat, hence NaN, in most paths and is summarized by the few where
it traded. The verdict instead DISCLOSES, without judging, how much of the replay
the variant was active (``headline.active_span``: days active, first active date,
active-span Sharpe); see ``.claude/validation_owner_sharpe_basis_finding.md``.

Everything fails closed (CONSTRAINT #6): a missing, stale or unparseable
file, a missing field or a non-finite number is ``deployable=False`` with
the exact reason. A live configuration that matches no variant is
unvalidated, also False. Settings the replay cannot model (the earnings
blackout: no point-in-time record of scheduled earnings dates exists; the
cold-start probe weight) are left out of the match and named in the reason.

Every other order source (the Robinhood ``advisory``/``composed`` queue,
``flatten_on_kill``, ``mcp-agent``, ``agentic_dryrun``) has no validation
owner: ``deployable=None``, an honest gap, never a pass.

Stdlib + ``validation.thresholds`` only at import time; the variant table is
imported lazily so the risk gate and preflight stay light.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from validation import thresholds as _thr

#: The automated paper pipeline's strategy id (main_orchestrator.PIPELINE_STRATEGY_ID).
MAIN_PIPELINE_STRATEGY_ID = "main_pipeline"
#: Validation entry that owns main_pipeline (validation.paper_rules_replay.FAMILY_STRATEGY_ID).
PAPER_RULES_FAMILY_ID = "paper_rules_family"
#: Same staleness bound as the preflight check.
DEFAULT_MAX_AGE_DAYS = 30

_REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REPORTS_DIR = _REPO_ROOT / "reports"

#: Order sources with no validation owner (disclosed, never passed).
UNOWNED_ORDER_SOURCES: Tuple[str, ...] = ("advisory", "composed", "flatten_on_kill", "mcp-agent")

NO_OWNER_REASON = "no validation owner (no backtest covers this order source)"


@dataclass(frozen=True)
class ValidationVerdict:
    strategy_id: str
    deployable: Optional[bool]
    reason: str
    validated_by: Optional[str] = None
    matched_variant: Optional[str] = None
    disclosures: Tuple[str, ...] = field(default_factory=tuple)
    metrics: Mapping[str, Any] = field(default_factory=dict)


def summary_path(strategy_id: str, reports_dir: Optional[Path] = None) -> Path:
    return Path(reports_dir or DEFAULT_REPORTS_DIR) / f"{strategy_id}_validation_summary.json"


def diagnostics_path(strategy_id: str, reports_dir: Optional[Path] = None) -> Path:
    """The side report ``scripts/refresh_validations.py::_validate_single_strategy``
    writes next to the harness summary (same naming)."""
    return Path(reports_dir or DEFAULT_REPORTS_DIR) / f"{strategy_id}_paper_rules_diagnostics.json"


def _finite(value: Any) -> Optional[float]:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _num(value: Any) -> float:
    v = _finite(value)
    return 0.0 if v is None else v


def live_paper_rules_config(settings_obj: Any) -> Dict[str, Any]:
    """The live settings the paper-rules replay models, normalized.

    ``cooldown_days`` only acts after an ATR stop, so it is 0 whenever the
    stop is off (the live default is 5 with the stop off, which is V0)."""
    atr = _num(getattr(settings_obj, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", 0.0))
    cooldown = int(_num(getattr(settings_obj, "PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS", 0)))
    return {
        "regime": "calibrated" if bool(getattr(settings_obj, "HMM_REGIME_CALIBRATION_ENABLED", False)) else "raw",
        "entry_cap": int(_num(getattr(settings_obj, "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY", 0))),
        "sector_cap": int(_num(getattr(settings_obj, "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR", 0))),
        "atr_stop_multiple": atr,
        "cooldown_days": cooldown if atr > 0 else 0,
        "max_runup_20d": _num(getattr(settings_obj, "PAPER_PIPELINE_MAX_RUNUP_20D", 0.0)),
    }


def unreplayed_settings(settings_obj: Any) -> List[str]:
    """Live settings that are on but that the replay cannot model."""
    out: List[str] = []
    blackout = int(_num(getattr(settings_obj, "PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS", 0)))
    if blackout > 0:
        out.append(f"PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS={blackout} is on but not replayable "
                   "(no point-in-time record of scheduled earnings dates): unvalidated")
    probe = _num(getattr(settings_obj, "PAPER_PIPELINE_PROBE_WEIGHT", 0.0))
    if probe > 0:
        out.append(f"PAPER_PIPELINE_PROBE_WEIGHT={probe:g} (cold-start probe sizing) is not modelled "
                   "by the replay: unvalidated")
    # Paper-only regime rules a rule-study adoption can set (Stage 3).
    floor = getattr(settings_obj, "PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER", None)
    if floor is not None:
        out.append(f"PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER={floor!r} (paper-only regime size floor) is not "
                   "modelled by the replay: unvalidated")
    if getattr(settings_obj, "PAPER_PIPELINE_REGIME_VETO_ENABLED", False) is True:
        out.append("PAPER_PIPELINE_REGIME_VETO_ENABLED=True (paper-only full regime veto) is not modelled "
                   "by the replay: unvalidated")
    # Rule study S5's adoption keys (execution/rule_study_promotion.py): they
    # change main_pipeline's paper EXITS, which the replay does not model
    # (validation/paper_rules_replay.py has no trailing or time stop).
    out.extend(_unreplayed_exit_rules(settings_obj))
    # Rule study S6's adoption key: sizes every main_pipeline paper BUY at the
    # probe weight, which the replay does not model either.
    if getattr(settings_obj, "PAPER_PIPELINE_FLAT_PROBE_SIZING", False) is True:
        out.append("PAPER_PIPELINE_FLAT_PROBE_SIZING=True (paper-only flat probe sizing) is not modelled "
                   "by the replay: unvalidated")
    return out


def _unreplayed_exit_rules(settings_obj: Any) -> List[str]:
    """Active S5 exit rules. These BLOCK deployability (``resolve_validation``
    returns ``deployable=False``) while on: an exit rule the replay never ran
    cannot ride on the replayed variant's DSR/Sharpe/MaxDD."""
    out: List[str] = []
    if getattr(settings_obj, "PAPER_PIPELINE_TRAILING_STOP_ENABLED", False) is True:
        out.append("PAPER_PIPELINE_TRAILING_STOP_ENABLED=True (S5 trailing stop on main_pipeline paper exits) "
                   "is not modelled by the replay: unvalidated")
    sessions = int(_num(getattr(settings_obj, "PAPER_PIPELINE_TIME_STOP_SESSIONS", 0)))
    if sessions > 0:
        out.append(f"PAPER_PIPELINE_TIME_STOP_SESSIONS={sessions} (S5 time stop on main_pipeline paper exits) "
                   "is not modelled by the replay: unvalidated")
    return out


def match_variant(config: Mapping[str, Any]) -> Optional[str]:
    """Key of the pre-registered variant whose rules equal ``config``, else None.

    Only raw/calibrated variants can match: N and NONE are reference gates
    the live pipeline cannot run."""
    from validation.paper_rules_replay import VARIANTS  # noqa: PLC0415 -- lazy, keeps import light

    for key, spec in VARIANTS.items():
        if spec.regime != config["regime"]:
            continue
        spec_cooldown = spec.cooldown_days if spec.atr_stop_multiple > 0 else 0
        if (spec.entry_cap == config["entry_cap"]
                and spec.sector_cap == config["sector_cap"]
                and math.isclose(spec.atr_stop_multiple, config["atr_stop_multiple"], abs_tol=1e-9)
                and spec_cooldown == config["cooldown_days"]
                and math.isclose(spec.max_runup_20d, config["max_runup_20d"], abs_tol=1e-9)):
            return key
    return None


def _load_summary(path: Path) -> Tuple[Optional[dict], Optional[str]]:
    if not path.exists():
        return None, f"{path.name} not found (run the paper-rules validation)"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 -- fail closed with the reason
        return None, f"{path.name} unreadable: {type(exc).__name__}: {exc}"
    if not isinstance(data, dict):
        return None, f"{path.name} is not a JSON object"
    return data, None


def _stale_reason(data: Mapping[str, Any], today: date, max_age_days: int) -> Optional[str]:
    report_date = data.get("report_date")
    if not isinstance(report_date, str) or not report_date:
        return "report_date missing"
    try:
        d = date.fromisoformat(report_date[:10])
    except ValueError:
        return f"report_date {report_date!r} unparseable"
    if d < today - timedelta(days=max_age_days):
        return f"report is {d.isoformat()} (older than {max_age_days}d)"
    return None


def _load_paper_rules_diagnostics(
    summary: Mapping[str, Any], reports_dir: Optional[Path] = None,
) -> Tuple[Optional[dict], Optional[str]]:
    """The family run's paper-rules diagnostics, or the reason they can't be used.

    An embedded ``paper_rules_diagnostics`` mapping in the summary wins. Otherwise
    the side report is read, and it must belong to the summary's run: its
    ``replay_span`` (the replay's first/last date) must equal the summary's
    ``[start_date, end_date]`` (the harness's first/last return date, the same
    dates). File mtimes are not used: the harness re-writes summaries during its
    family recompute, so they don't order reliably.
    """
    embedded = summary.get("paper_rules_diagnostics")
    if isinstance(embedded, Mapping):
        return dict(embedded), None
    side, err = _load_summary(diagnostics_path(PAPER_RULES_FAMILY_ID, reports_dir))
    if err:
        return None, f"{PAPER_RULES_FAMILY_ID}: paper_rules diagnostics unavailable: {err}"
    span = side.get("replay_span")
    start, end = summary.get("start_date"), summary.get("end_date")
    if (not isinstance(span, (list, tuple)) or len(span) != 2
            or not all(isinstance(s, str) and s for s in span)
            or not isinstance(start, str) or not start or not isinstance(end, str) or not end):
        return None, (f"{PAPER_RULES_FAMILY_ID}: cannot confirm the diagnostics belong to this "
                      f"summary's run (replay_span={span!r}, summary span={start!r}..{end!r})")
    side_span = (span[0][:10], span[1][:10])
    summary_span = (start[:10], end[:10])
    if side_span != summary_span:
        return None, (f"{PAPER_RULES_FAMILY_ID}: diagnostics are from a different run "
                      f"(replay_span {side_span[0]}..{side_span[1]} vs summary "
                      f"{summary_span[0]}..{summary_span[1]}); re-run the paper-rules validation")
    return side, None


def _live_ensemble_id(settings_obj: Any) -> Optional[str]:
    """Live ``HMM_ENSEMBLE_SEEDS`` x ``HMM_ENSEMBLE_WINDOW_DAYS`` as an
    ensemble id, or None when either is missing, empty or not all integers."""
    parts = []
    for prefix, setting in (("s", "HMM_ENSEMBLE_SEEDS"), ("w", "HMM_ENSEMBLE_WINDOW_DAYS")):
        values = getattr(settings_obj, setting, None)
        if not isinstance(values, (list, tuple)) or not values or not all(
            isinstance(v, int) and not isinstance(v, bool) for v in values
        ):
            return None
        parts.append(prefix + ",".join(str(v) for v in sorted(values)))
    return "|".join(parts)


def _calibration_mismatch(variant_diag: Mapping[str, Any], settings_obj: Any) -> Optional[str]:
    """A calibrated variant was validated at one (T, k, w, F, C, E) cell; the live
    temperature / smoothing / sideways weight / transition floor / credit input / fit ensemble
    must be that cell. A cell without ``F`` predates the transition floor, so it was run at
    floor 0.0 and is compared as such (never skipped: a live floor > 0 against
    an old run is unvalidated)."""
    cell = variant_diag.get("calibration_cell")
    if not isinstance(cell, Mapping):
        return "calibration_cell missing for a calibrated variant"
    pairs = (("T", "HMM_CALIBRATION_TEMPERATURE"), ("k", "HMM_CALIBRATION_SMOOTHING_SESSIONS"),
             ("w", "HMM_SIDEWAYS_RISK_WEIGHT"))
    diffs = []
    for cell_key, setting in pairs:
        if cell_key not in cell:
            continue  # older diagnostics recorded only T and k
        validated = _finite(cell.get(cell_key))
        live = _finite(getattr(settings_obj, setting, None))
        if validated is None or live is None:
            return f"calibration cell {cell_key} or live {setting} unreadable"
        if not math.isclose(validated, live, abs_tol=1e-9):
            diffs.append(f"{setting}={live:g} (validated {cell_key}={validated:g})")
    floor_validated = _finite(cell.get("F", 0.0))
    floor_live = _finite(getattr(settings_obj, "HMM_CALIBRATION_TRANSITION_FLOOR", None))
    if floor_validated is None or floor_live is None:
        return "calibration cell F or live HMM_CALIBRATION_TRANSITION_FLOOR unreadable"
    if not math.isclose(floor_validated, floor_live, abs_tol=1e-9):
        diffs.append(f"HMM_CALIBRATION_TRANSITION_FLOOR={floor_live:g} (validated F={floor_validated:g})")
    # Credit input ("C"): the FRED series, or "none" with the feature off --
    # regime.hmm_regime.credit_input_id's rule, re-stated here so this module
    # stays free of hmmlearn (tests pin the two together). A cell without "C"
    # predates the choice of series and was run on HY OAS.
    credit_validated = cell.get("C", "BAMLH0A0HYM2")
    credit_flag = getattr(settings_obj, "HMM_CREDIT_SPREAD_FEATURE_ENABLED", None)
    credit_series = getattr(settings_obj, "HMM_CREDIT_SPREAD_SERIES", None)
    if not isinstance(credit_validated, str) or not isinstance(credit_flag, bool) or (
        credit_flag and not isinstance(credit_series, str)
    ):
        return "calibration cell C or live HMM credit input unreadable"
    credit_live = credit_series if credit_flag else "none"
    if credit_live != credit_validated:
        diffs.append(f"HMM credit input={credit_live} (validated C={credit_validated})")
    # Fit ensemble ("E"): regime.hmm_regime.ensemble_id's rule ("s<sorted
    # seeds>|w<sorted windows>"), re-stated here to stay free of hmmlearn
    # (tests pin the two together). A cell without "E" predates the ensemble
    # and was run on the single fit, seed 42 over 504 days.
    ensemble_validated = cell.get("E", "s42|w504")
    ensemble_live = _live_ensemble_id(settings_obj)
    if not isinstance(ensemble_validated, str) or ensemble_live is None:
        return "calibration cell E or live HMM ensemble unreadable"
    if ensemble_live != ensemble_validated:
        diffs.append(f"HMM ensemble={ensemble_live} (validated E={ensemble_validated})")
    if diffs:
        return "live calibration differs from the validated cell: " + ", ".join(diffs) + " (unvalidated)"
    return None


def resolve_validation(
    strategy_id: str,
    *,
    settings_obj: Any = None,
    reports_dir: Optional[Path] = None,
    today: Optional[date] = None,
    max_age_days: int = DEFAULT_MAX_AGE_DAYS,
) -> ValidationVerdict:
    """Verdict for ``strategy_id``. Never raises."""
    try:
        return _resolve(strategy_id, settings_obj=settings_obj, reports_dir=reports_dir,
                        today=today, max_age_days=max_age_days)
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6: fail closed, never crash
        if strategy_id != MAIN_PIPELINE_STRATEGY_ID:
            return ValidationVerdict(strategy_id, None, NO_OWNER_REASON)
        return ValidationVerdict(strategy_id, False,
                                 f"validation resolver error: {type(exc).__name__}: {exc}",
                                 validated_by=PAPER_RULES_FAMILY_ID)


def _active_span_disclosure(vdiag: Mapping[str, Any]) -> Tuple[str, Dict[str, Any]]:
    """``(clause, metrics)`` describing how much of the replay the variant traded.

    Read from ``vdiag["headline"]["active_span"]`` (``prr.active_span_metrics``). A
    DISCLOSURE only: it never enters the pass/fail judgment (the gate stays the
    full-sample basis) and a report from before the key existed, or a malformed
    mapping, yields ``("", {})`` rather than a guessed number. A Sharpe that is
    missing or non-finite is omitted from the clause, never shown as 0.0.
    """
    headline = vdiag.get("headline")
    span = headline.get("active_span") if isinstance(headline, Mapping) else None
    if not isinstance(span, Mapping):
        return "", {}
    total = _finite(span.get("total_days"))
    if total is None or total <= 0:
        return "", {}
    total_days = int(total)
    first = span.get("first_active_date")
    active = _finite(span.get("active_days"))
    has_first = isinstance(first, str) and bool(first)
    if not has_first:
        # "Never traded" only when the report itself says so (no first date and no
        # active days); a mapping that reports active days without a date is
        # malformed, not evidence of no trading.
        if active is None or active == 0:
            return (f"; the replay never traded in its {total_days} days",
                    {"active_days": 0, "total_days": total_days})
        return "", {}
    if active is None:
        return "", {}
    active_days = int(active)
    sharpe = _finite(span.get("sharpe"))
    clause = f"; replay active span {active_days} of {total_days} days since {first}"
    clause += (f", active-span Sharpe {sharpe:.3f}" if sharpe is not None
               else ", active-span Sharpe unavailable")
    return clause, {"active_days": active_days, "total_days": total_days,
                    "first_active_date": first, "active_span_sharpe": sharpe}


def _resolve(strategy_id, *, settings_obj, reports_dir, today, max_age_days) -> ValidationVerdict:
    if strategy_id != MAIN_PIPELINE_STRATEGY_ID:
        return ValidationVerdict(strategy_id, None, NO_OWNER_REASON)
    if settings_obj is None:
        from settings import settings as settings_obj  # noqa: PLC0415
    today = today or date.today()
    disclosures = tuple(unreplayed_settings(settings_obj))

    def with_disclosures(reason: str) -> str:
        return reason + ("" if not disclosures else " | not replayed: " + "; ".join(disclosures))

    def fail(reason: str, variant: Optional[str] = None, metrics: Optional[dict] = None) -> ValidationVerdict:
        return ValidationVerdict(strategy_id, False, with_disclosures(reason), PAPER_RULES_FAMILY_ID,
                                 variant, disclosures, metrics or {})

    config = live_paper_rules_config(settings_obj)
    variant = match_variant(config)
    exit_rules = _unreplayed_exit_rules(settings_obj)
    if exit_rules:
        # Fail closed: the replayed variant's metrics say nothing about a live
        # exit rule the replay never ran.
        return fail("an S5 exit rule is active that the paper-rules replay does not model, so the live "
                    "config is not covered by any validation: " + "; ".join(exit_rules), variant)
    if variant is None:
        return fail(f"live paper-rules config {config} matches no pre-registered variant (unvalidated)")

    data, err = _load_summary(summary_path(PAPER_RULES_FAMILY_ID, reports_dir))
    if err:
        return fail(err, variant)
    stale = _stale_reason(data, today, max_age_days)
    if stale:
        return fail(f"{PAPER_RULES_FAMILY_ID}: {stale}", variant)
    if data.get("deployable") is not True:
        return fail(f"{PAPER_RULES_FAMILY_ID}: deployable={data.get('deployable')!r} "
                    f"(PBO={data.get('pbo')}, DSR={data.get('dsr')})", variant)

    diag, diag_err = _load_paper_rules_diagnostics(data, reports_dir)
    if diag_err:
        return fail(diag_err, variant)
    variants = diag.get("variants") if isinstance(diag.get("variants"), Mapping) else {}
    vdiag = variants.get(variant)
    if not isinstance(vdiag, Mapping):
        return fail(f"{PAPER_RULES_FAMILY_ID}: no diagnostics for variant {variant}", variant)
    if config["regime"] == "calibrated":
        mismatch = _calibration_mismatch(vdiag, settings_obj)
        if mismatch:
            return fail(mismatch, variant)

    full = ((vdiag.get("headline") or {}).get("full") or {}) if isinstance(vdiag.get("headline"), Mapping) else {}
    sel = diag.get("selection_and_dsr") if isinstance(diag.get("selection_and_dsr"), Mapping) else {}
    per = (sel.get("per_variant") or {}).get(variant) if isinstance(sel.get("per_variant"), Mapping) else None
    sharpe = _finite(full.get("sharpe")) if isinstance(full, Mapping) else None
    max_dd = _finite(full.get("max_drawdown")) if isinstance(full, Mapping) else None
    dsr = _finite(per.get("dsr_family_trials")) if isinstance(per, Mapping) else None
    trials = sel.get("effective_trials")
    active_clause, active_metrics = _active_span_disclosure(vdiag)
    metrics = {"sharpe": sharpe, "max_drawdown": max_dd, "dsr_family_trials": dsr, "effective_trials": trials,
               "family_pbo": data.get("pbo"), "family_dsr": data.get("dsr"),
               "report_date": data.get("report_date"), **active_metrics}
    missing = [n for n, v in (("sharpe", sharpe), ("max_drawdown", max_dd), ("dsr_family_trials", dsr)) if v is None]
    if missing:
        return fail(f"variant {variant}: {', '.join(missing)} missing or non-finite", variant, metrics)

    failures = []
    if not dsr > _thr.DSR_MIN:
        failures.append(f"DSR({trials} trials)={dsr:.3f} <= {_thr.DSR_MIN}")
    if not sharpe > _thr.NET_SHARPE_MIN:
        failures.append(f"Sharpe={sharpe:.3f} <= {_thr.NET_SHARPE_MIN}")
    if not max_dd < _thr.MAX_DRAWDOWN_MAX:
        failures.append(f"MaxDD={max_dd:.1%} >= {_thr.MAX_DRAWDOWN_MAX:.0%}")
    if failures:
        return fail(f"live config = variant {variant}, which fails on its own: " + "; ".join(failures)
                    + active_clause, variant, metrics)
    return ValidationVerdict(
        strategy_id, True,
        with_disclosures(f"live config = variant {variant}: DSR({trials} trials)={dsr:.3f}, Sharpe={sharpe:.3f}, "
         f"MaxDD={max_dd:.1%}; family deployable (PBO={data.get('pbo')}, DSR={data.get('dsr')}, "
         f"{data.get('report_date')}){active_clause}"),
        PAPER_RULES_FAMILY_ID, variant, disclosures, metrics,
    )
