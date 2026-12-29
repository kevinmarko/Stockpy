"""
InvestYo Quant Platform - Model champion/challenger promotion check
==================================================================
A retrain used to replace the live model unconditionally: the new pickle was
saved under today's date (so ``<Class>.load_latest()`` picked it at once) and
the registry row was overwritten with its metrics, even when it measured worse
than the model it replaced. This module decides, before anything is written,
whether a freshly trained model (the *challenger*) may replace the model that
the registry row currently describes (the *champion*).

The rule (``decide_promotion``), first match wins:

1. ``force`` or ``settings.ML_CHAMPION_CHALLENGER_ENABLED`` off: promote.
2. No champion to defend: the row has no ``artifact_file``, that file is not in
   the models dir, or the row lacks a measured DSR or PBO. Promote.
3. The challenger's CPCV could not run (DSR or PBO is None/non-finite) while
   the champion is measured: keep the champion. An unmeasured model never
   replaces a measured one (CONSTRAINT #4).
4. Deployability first (``ml.registry_io.compute_deployable``, recomputed from
   the row's metrics, never read from its ``deployable`` flag): only the
   challenger deployable, promote; only the champion deployable, keep.
5. Same deployability: keep the champion only when the challenger is clearly
   worse, i.e. its DSR is lower by more than ``ML_PROMOTION_DSR_TOLERANCE`` or
   its PBO is higher by more than ``ML_PROMOTION_PBO_TOLERANCE``. Otherwise
   promote: a model that measures about the same and has seen newer data is
   the better one to run.

What the comparison is, and is not: both sides are honest out-of-sample CPCV
estimates of the same training recipe, but on different training windows (the
challenger's is usually longer). It is not a head-to-head on identical dates;
that needs a frozen holdout the trainers do not have yet.

A kept champion means the trainer saves the challenger under
``<models_dir>/challengers/`` (the loaders and ``pilots/models.py`` never look
there: both list the models dir non-recursively) and leaves the registry row
untouched. Every decision appends one JSON line to
``<models_dir>/promotion_log.jsonl``.

Pure, dependency-light: no model, pandas or LightGBM imports.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
import math
from pathlib import Path
from typing import Any, Mapping, Optional

logger = logging.getLogger("ML.ModelPromotion")

CHALLENGER_DIRNAME = "challengers"
PROMOTION_LOG_NAME = "promotion_log.jsonl"

# Reason codes (stable strings: they go into the JSONL log).
REASON_FORCED = "forced"
REASON_DISABLED = "check_disabled"
REASON_NO_CHAMPION = "no_champion"
REASON_CHAMPION_ARTIFACT_MISSING = "champion_artifact_missing"
REASON_CHAMPION_UNMEASURED = "champion_unmeasured"
REASON_CHALLENGER_UNMEASURED = "challenger_unmeasured"
REASON_ONLY_CHALLENGER_DEPLOYABLE = "only_challenger_deployable"
REASON_ONLY_CHAMPION_DEPLOYABLE = "only_champion_deployable"
REASON_WORSE_DSR = "challenger_dsr_clearly_worse"
REASON_WORSE_PBO = "challenger_pbo_clearly_worse"
REASON_NOT_CLEARLY_WORSE = "challenger_not_clearly_worse"


def _finite_or_none(value: Any) -> Optional[float]:
    """``float(value)`` when it is a finite number, else None (NaN never compares)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


@dataclass(frozen=True)
class ModelScore:
    """One side of the comparison: an artifact and its measured CPCV metrics."""

    artifact_file: Optional[str]
    cpcv_dsr: Optional[float]
    pbo: Optional[float]

    @property
    def measured(self) -> bool:
        return self.cpcv_dsr is not None and self.pbo is not None

    @property
    def deployable(self) -> bool:
        from ml.registry_io import compute_deployable

        return compute_deployable(self.cpcv_dsr, self.pbo)

    def as_dict(self) -> dict:
        return {
            "artifact_file": self.artifact_file,
            "cpcv_dsr": self.cpcv_dsr,
            "pbo": self.pbo,
            "deployable": self.deployable,
        }


@dataclass(frozen=True)
class PromotionDecision:
    """Outcome of :func:`decide_promotion`."""

    promote: bool
    reason: str
    champion: Optional[ModelScore] = None
    challenger: Optional[ModelScore] = None
    details: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "promote": self.promote,
            "reason": self.reason,
            "champion": self.champion.as_dict() if self.champion else None,
            "challenger": self.challenger.as_dict() if self.challenger else None,
            "details": dict(self.details),
        }


def champion_from_row(row: Optional[Mapping[str, Any]]) -> Optional[ModelScore]:
    """The champion described by a registry row, or None when there is no row."""
    if not isinstance(row, Mapping):
        return None
    artifact = row.get("artifact_file")
    return ModelScore(
        artifact_file=str(artifact) if artifact else None,
        cpcv_dsr=_finite_or_none(row.get("cpcv_dsr")),
        pbo=_finite_or_none(row.get("pbo")),
    )


def _settings_value(name: str, fallback: Any) -> Any:
    try:
        from settings import settings as _settings

        return getattr(_settings, name, fallback)
    except Exception:  # noqa: BLE001 - settings unavailable: documented fallback
        return fallback


def decide_promotion(
    champion_row: Optional[Mapping[str, Any]],
    champion_artifact_exists: bool,
    challenger_dsr: Any,
    challenger_pbo: Any,
    *,
    challenger_artifact: Optional[str] = None,
    enabled: Optional[bool] = None,
    dsr_tolerance: Optional[float] = None,
    pbo_tolerance: Optional[float] = None,
    force: bool = False,
) -> PromotionDecision:
    """Decide whether the challenger replaces the champion (rule in the module doc).

    ``enabled``/``dsr_tolerance``/``pbo_tolerance`` default to
    ``settings.ML_CHAMPION_CHALLENGER_ENABLED`` / ``ML_PROMOTION_DSR_TOLERANCE``
    / ``ML_PROMOTION_PBO_TOLERANCE``. Never raises.
    """
    if enabled is None:
        enabled = bool(_settings_value("ML_CHAMPION_CHALLENGER_ENABLED", True))
    if dsr_tolerance is None:
        dsr_tolerance = _settings_value("ML_PROMOTION_DSR_TOLERANCE", 0.05)
    if pbo_tolerance is None:
        pbo_tolerance = _settings_value("ML_PROMOTION_PBO_TOLERANCE", 0.10)
    # A non-finite or negative tolerance falls back to 0 (strictest): NaN must
    # never pass a comparison, and a negative margin would invert the rule.
    dsr_tol = _finite_or_none(dsr_tolerance)
    pbo_tol = _finite_or_none(pbo_tolerance)
    dsr_tol = max(0.0, dsr_tol) if dsr_tol is not None else 0.0
    pbo_tol = max(0.0, pbo_tol) if pbo_tol is not None else 0.0
    details = {"dsr_tolerance": dsr_tol, "pbo_tolerance": pbo_tol}

    challenger = ModelScore(
        artifact_file=challenger_artifact,
        cpcv_dsr=_finite_or_none(challenger_dsr),
        pbo=_finite_or_none(challenger_pbo),
    )
    champion = champion_from_row(champion_row)

    def _decide(promote: bool, reason: str) -> PromotionDecision:
        return PromotionDecision(promote, reason, champion, challenger, details)

    if force:
        return _decide(True, REASON_FORCED)
    if not enabled:
        return _decide(True, REASON_DISABLED)
    if champion is None or champion.artifact_file is None:
        return _decide(True, REASON_NO_CHAMPION)
    if not champion_artifact_exists:
        return _decide(True, REASON_CHAMPION_ARTIFACT_MISSING)
    if not champion.measured:
        return _decide(True, REASON_CHAMPION_UNMEASURED)
    if not challenger.measured:
        return _decide(False, REASON_CHALLENGER_UNMEASURED)

    if challenger.deployable and not champion.deployable:
        return _decide(True, REASON_ONLY_CHALLENGER_DEPLOYABLE)
    if champion.deployable and not challenger.deployable:
        return _decide(False, REASON_ONLY_CHAMPION_DEPLOYABLE)

    # Both sides are measured here, so all four metrics are finite floats.
    dsr_drop = float(champion.cpcv_dsr or 0.0) - float(challenger.cpcv_dsr or 0.0)
    pbo_rise = float(challenger.pbo or 0.0) - float(champion.pbo or 0.0)
    details.update({"dsr_drop": dsr_drop, "pbo_rise": pbo_rise})
    if dsr_drop > dsr_tol:
        return _decide(False, REASON_WORSE_DSR)
    if pbo_rise > pbo_tol:
        return _decide(False, REASON_WORSE_PBO)
    return _decide(True, REASON_NOT_CLEARLY_WORSE)


def read_registry_row(model_key: str, registry_path: Optional[Path] = None) -> tuple[Optional[dict], Optional[str]]:
    """``(row, error)`` for ``model_key`` in the merged registry.

    ``row`` is None when the registry has no such row or could not be read;
    ``error`` carries the read failure (logged by the caller's decision).
    """
    try:
        from ml.registry_io import load_registry

        data = load_registry(registry_path)
    except Exception as exc:  # noqa: BLE001 - a bad read means "no champion known"
        return None, f"{type(exc).__name__}: {exc}"
    models = data.get("models") if isinstance(data, dict) else None
    row = models.get(model_key) if isinstance(models, dict) else None
    return (dict(row) if isinstance(row, Mapping) else None), None


def champion_artifact_exists(row: Optional[Mapping[str, Any]], models_dir: Path) -> bool:
    """Whether the row's ``artifact_file`` is a file in ``models_dir``."""
    if not isinstance(row, Mapping):
        return False
    name = row.get("artifact_file")
    if not name:
        return False
    # artifact_file is a bare file name; a name with a path in it is not ours.
    if Path(str(name)).name != str(name):
        return False
    try:
        return (Path(models_dir) / str(name)).is_file()
    except OSError:
        return False


def challenger_path(models_dir: Path, file_name: str) -> Path:
    """Where a challenger that did not replace the champion is saved."""
    return Path(models_dir) / CHALLENGER_DIRNAME / file_name


def evaluate(
    model_key: str,
    *,
    models_dir: Path,
    registry_path: Optional[Path],
    challenger_dsr: Any,
    challenger_pbo: Any,
    challenger_artifact: Optional[str],
    force: bool = False,
) -> PromotionDecision:
    """Read the champion from the registry and the models dir, then decide."""
    row, error = read_registry_row(model_key, registry_path)
    decision = decide_promotion(
        row,
        champion_artifact_exists(row, models_dir),
        challenger_dsr,
        challenger_pbo,
        challenger_artifact=challenger_artifact,
        force=force,
    )
    if error is not None:
        decision.details["registry_read_error"] = error
        logger.warning(
            "Promotion check for %s: registry unreadable (%s); treating as no champion.",
            model_key, error,
        )
    return decision


def append_promotion_log(models_dir: Path, model_key: str, decision: PromotionDecision, *, saved_to: Optional[str]) -> bool:
    """Append one JSON line describing ``decision``. Never raises; False on failure."""
    record = {
        "logged_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "model_key": model_key,
        "saved_to": saved_to,
        **decision.as_dict(),
    }
    path = Path(models_dir) / PROMOTION_LOG_NAME
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, sort_keys=True, default=str) + "\n")
            fh.flush()
        return True
    except Exception as exc:  # noqa: BLE001 - the log must never stop a training run
        logger.warning("Could not append promotion log %s: %s", path, exc)
        return False


def describe(model_key: str, decision: PromotionDecision) -> str:
    """One log line for operators."""
    verb = "PROMOTED" if decision.promote else "KEPT CURRENT MODEL"
    ch = decision.champion.as_dict() if decision.champion else None
    cl = decision.challenger.as_dict() if decision.challenger else None
    return f"{model_key}: {verb} ({decision.reason}); champion={ch} challenger={cl}"


__all__ = [
    "CHALLENGER_DIRNAME",
    "PROMOTION_LOG_NAME",
    "ModelScore",
    "PromotionDecision",
    "append_promotion_log",
    "challenger_path",
    "champion_artifact_exists",
    "champion_from_row",
    "decide_promotion",
    "describe",
    "evaluate",
    "read_registry_row",
]
